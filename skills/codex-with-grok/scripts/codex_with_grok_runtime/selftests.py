from __future__ import annotations

import argparse
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .artifacts import verify_artifacts
from .common import CHILD_MARKER_NAME, DelegateError
from .io_utils import load_json, read_text, write_text
from .paths import repo_root, runtime_python_root
from .reports import text_has_required_report_headings


def assert_true(condition: bool, name: str) -> None:
    if not condition:
        raise DelegateError(f"[{name}] assertion failed")


def assert_equal(actual: Any, expected: Any, name: str) -> None:
    if actual != expected:
        raise DelegateError(f"[{name}] expected '{expected}' but got '{actual}'")


def run_delegate_subprocess(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, str(runtime_python_root() / "delegate_to_grok.py"), *args],
        cwd=str(repo_root()),
        text=True,
        capture_output=True,
        env=merged_env,
    )


def write_task_file(root: Path, task_id: str, text: str) -> Path:
    task_file = root / f"{task_id}.md"
    write_text(
        task_file,
        f"""# Delegate Runtime Self-Test Task

Goal
{text}

Allowed Scope
- skills/codex-with-grok

Forbidden Actions
- Do not edit README.md.
- Do not invoke nested delegate runs.

Acceptance Criteria
- The runtime behavior under test is exercised.
- The worker report contains concrete verification evidence.

Verification
- self-test command executed

Report Requirements
- Status / Role / Summary / Changed Files / Verification / Findings / Final Result / Risks Or Follow-ups
""",
    )
    return task_file


def delegate_task_args(root: Path, task_id: str, text: str, role: str = "researcher", workflow_id: str = "wf-selftest") -> list[str]:
    return [
        "-TaskFile",
        str(write_task_file(root, task_id, text)),
        "-WorkflowId",
        workflow_id,
        "-TaskId",
        task_id,
        "-Role",
        role,
        "-SessionKey",
        f"{workflow_id}-{task_id}",
        "-SessionLeaseWaitSeconds",
        "0",
    ]


def structured_report(role: str = "researcher", status: str = "DONE") -> str:
    return "\n".join(
        (
            "Status",
            status,
            "",
            "Role",
            role,
            "",
            "Summary",
            "Fake Grok completed the delegated task.",
            "",
            "Changed Files",
            "None",
            "",
            "Verification",
            "- fake verification passed",
            "",
            "Findings",
            "- none",
            "",
            "Final Result",
            status,
            "",
            "Risks Or Follow-ups",
            "None",
        )
    )


def make_fake_grok_bin(temp_root: Path, report: str | None = None, exit_code: int = 0) -> Path:
    bin_dir = temp_root / "fake-grok-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    body = report if report is not None else structured_report()
    if os.name == "nt":
        fake = bin_dir / "grok.cmd"
        escaped = body.replace("\n", "\r\n")
        write_text(fake, "@echo off\nmore > nul\n" + "\n".join(f"echo {line}" for line in escaped.splitlines()) + f"\nexit /b {exit_code}\n")
    else:
        fake = bin_dir / "grok"
        quoted = body.replace("'", "'\"'\"'")
        write_text(fake, f"#!/bin/sh\ncat >/dev/null\nprintf '%s\\n' '{quoted}'\nexit {exit_code}\n")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return bin_dir


def run_id_from_output(output: str) -> str:
    for line in output.splitlines():
        if line.startswith("RunId:"):
            return line.split(":", 1)[1].strip()
    raise DelegateError(f"RunId line missing from output:\n{output}")


def run_test_runtime(_: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="codex_with_grok_delegate_runtime_") as tmp:
        root = Path(tmp)

        missing_marker = run_delegate_subprocess(
            [*delegate_task_args(root, "marker-rejection", "marker rejection probe"), "-ArtifactRoot", str(root / "marker"), "-DryRun"],
            env={CHILD_MARKER_NAME: ""},
        )
        assert_true(missing_marker.returncode != 0, "missing-child-thread-marker-fails")
        assert_true(f"{CHILD_MARKER_NAME}=1" in (missing_marker.stdout + missing_marker.stderr), "missing-child-thread-marker-names-required-marker")

        dry_root = root / "dry"
        dry = run_delegate_subprocess(
            [*delegate_task_args(root, "dry-run-probe", "dry run probe"), "-ArtifactRoot", str(dry_root), "-MaxRetryCount", "2", "-DryRun"],
            env={CHILD_MARKER_NAME: "1"},
        )
        assert_equal(dry.returncode, 0, "dry-run-succeeds")
        dry_run_id = run_id_from_output(dry.stdout)
        dry_output = read_text(dry_root / f"grok_{dry_run_id}.md")
        assert_true(text_has_required_report_headings(dry_output), "dry-run-output-structured")
        verify_artifacts(dry_run_id, str(dry_root))

        fake_bin = make_fake_grok_bin(root)
        run_root = root / "real"
        env = {
            CHILD_MARKER_NAME: "1",
            "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "GROK_TIMEOUT_SECONDS": "30",
        }
        run = run_delegate_subprocess(
            [*delegate_task_args(root, "fake-grok", "fake Grok success probe"), "-ArtifactRoot", str(run_root), "-MaxRetryCount", "0"],
            env=env,
        )
        assert_equal(run.returncode, 0, "fake-grok-run-succeeds")
        run_id = run_id_from_output(run.stdout)
        output = read_text(run_root / f"grok_{run_id}.md")
        config = load_json(run_root / f"config_{run_id}.json")
        status = load_json(run_root / f"status_{run_id}.json")
        assert_true(text_has_required_report_headings(output), "fake-grok-output-structured")
        assert_equal(config["runnerType"], "grok_cli", "fake-grok-config-runner")
        assert_equal(status["runnerType"], "grok_cli", "fake-grok-status-runner")
        assert_equal(status["status"], "completed", "fake-grok-status-completed")
        verify_artifacts(run_id, str(run_root))

        missing_cli_root = root / "missing-cli"
        missing_cli = run_delegate_subprocess(
            [*delegate_task_args(root, "missing-cli", "missing Grok CLI probe"), "-ArtifactRoot", str(missing_cli_root), "-MaxRetryCount", "0"],
            env={CHILD_MARKER_NAME: "1", "PATH": ""},
        )
        assert_true(missing_cli.returncode != 0, "missing-grok-cli-fails")
        missing_run_id = run_id_from_output(missing_cli.stdout)
        missing_status = load_json(missing_cli_root / f"status_{missing_run_id}.json")
        missing_output = read_text(missing_cli_root / f"grok_{missing_run_id}.md")
        assert_equal(missing_status["status"], "failed", "missing-grok-status-failed")
        assert_true("missing_grok_cli" in missing_status["failureSummary"], "missing-grok-summary-records-reason")
        assert_true(text_has_required_report_headings(missing_output), "missing-grok-output-structured")
        verify_artifacts(missing_run_id, str(missing_cli_root))

        print("delegate runtime tests passed")
        return 0


def run_test_session_pool(_: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="codex_with_grok_delegate_session_pool_") as tmp:
        root = Path(tmp)
        first = run_delegate_subprocess(
            [*delegate_task_args(root, "serial-a", "serial A"), "-ArtifactRoot", str(root), "-SessionMode", "PrimaryReuse", "-DryRun"],
            env={CHILD_MARKER_NAME: "1"},
        )
        assert_equal(first.returncode, 0, "first-primary-dryrun-succeeds")
        state = load_json(next((root / "session-pools").glob("*.json")))
        primary_id = str(state["primary"]["sessionId"])
        assert_true(primary_id, "primary-session-created")
        assert_equal(state["primary"]["status"], "available", "primary-released-after-dry-run")

        second = run_delegate_subprocess(
            [*delegate_task_args(root, "serial-b", "serial B"), "-ArtifactRoot", str(root), "-SessionMode", "PrimaryReuse", "-DryRun"],
            env={CHILD_MARKER_NAME: "1"},
        )
        assert_equal(second.returncode, 0, "second-primary-dryrun-succeeds")
        second_state = load_json(next((root / "session-pools").glob("*.json")))
        assert_equal(second_state["primary"]["sessionId"], primary_id, "primary-session-reused")

        split = run_delegate_subprocess(
            [
                *delegate_task_args(root, "split-scope", "split scope explicit dry run"),
                "-ArtifactRoot",
                str(root / "split"),
                "-Scope",
                "docs/codex_with_grok/windows_scripts;docs/codex_with_grok",
                "-Tests",
                "python -m compileall;git diff --check",
                "-DryRun",
            ],
            env={CHILD_MARKER_NAME: "1"},
        )
        assert_equal(split.returncode, 0, "split-scope-dryrun-succeeds")
        prompt_line = [line for line in split.stdout.splitlines() if line.startswith("Prompt:")][-1]
        prompt = read_text(Path(prompt_line.split(":", 1)[1].strip()))
        assert_true("- docs/codex_with_grok/windows_scripts\n- docs/codex_with_grok" in prompt, "semicolon-scope-splits")
        assert_true("- git diff --check" in prompt, "semicolon-tests-splits")

        print("delegate session pool tests passed")
        return 0
