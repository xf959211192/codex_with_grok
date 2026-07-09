#!/usr/bin/env python3
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys

from tests.task_helpers import compliant_task


REPO = Path(__file__).resolve().parents[1]
BUILD_ROOT = REPO / "build"
SMOKE_ROOT = BUILD_ROOT / "codex-with-grok-hook-smoke"


def reset_smoke_project() -> tuple[Path, Path, Path]:
    build_root = BUILD_ROOT.resolve()
    smoke_root = SMOKE_ROOT.resolve()
    if not smoke_root.is_relative_to(build_root):
        raise AssertionError(f"Refusing to reset smoke project outside build: {smoke_root}")

    if smoke_root.exists():
        shutil.rmtree(smoke_root)

    plugin_root = smoke_root / "installed-plugin"
    project_root = smoke_root / "project"
    workflow_root = plugin_root / "skills" / "codex-with-grok"
    plugin_root.mkdir(parents=True)
    project_root.mkdir(parents=True)

    shutil.copytree(REPO / ".codex-plugin", plugin_root / ".codex-plugin")
    shutil.copytree(REPO / "hooks", plugin_root / "hooks")
    shutil.copytree(
        REPO / "skills",
        plugin_root / "skills",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    (project_root / "AGENTS.md").write_text(
        "# Smoke Project\n\nAny 子代理 task here must route through codex-with-grok.\n",
        encoding="utf-8",
    )
    return plugin_root, workflow_root, project_root


def hooks_config(plugin_root: Path) -> dict:
    manifest = json.loads((plugin_root / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
    hooks_path = plugin_root / manifest["hooks"].removeprefix("./")
    return json.loads(hooks_path.read_text(encoding="utf-8"))


def run_hook(plugin_root: Path, project_root: Path, config: dict, event_name: str, payload: dict, root_env: str = "GROK_PLUGIN_ROOT") -> dict:
    command = config["hooks"][event_name][0]["hooks"][0]["command"]
    result = subprocess.run(
        command,
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=project_root,
        encoding="utf-8",
        env={**os.environ, root_env: str(plugin_root)},
        shell=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    if not result.stdout.strip():
        return {}
    return json.loads(result.stdout)


def delegate_command(workflow_root: Path, task_file: Path, artifact_root: Path) -> tuple[list[str], str]:
    if os.name == "nt":
        script = workflow_root / "windows_scripts" / "delegate_to_grok.ps1"
        argv = [
            "pwsh",
            "-NoProfile",
            "-File",
            str(script),
            "-TaskFile",
            str(task_file),
            "-WorkflowId",
            "wf-smoke",
            "-TaskId",
            "task-smoke",
            "-Role",
            "researcher",
            "-Scope",
            "AGENTS.md",
            "-ArtifactRoot",
            str(artifact_root),
            "-SessionMode",
            "PrimaryReuse",
            "-SessionKey",
            "smoke",
            "-DryRun",
        ]
        hook_text = (
            "$env:CODEX_GROK_CHILD_THREAD = '1'; "
            f'pwsh -NoProfile -File "{script.as_posix()}" '
            f'-TaskFile "{task_file.as_posix()}" '
            "-WorkflowId wf-smoke -TaskId task-smoke -Role researcher -Scope AGENTS.md "
            f'-ArtifactRoot "{artifact_root.as_posix()}" '
            "-SessionMode PrimaryReuse -SessionKey smoke -DryRun"
        )
        return argv, hook_text

    script = workflow_root / "macos_scripts" / "delegate_to_grok.sh"
    argv = [
        str(script),
        "-TaskFile",
        str(task_file),
        "-WorkflowId",
        "wf-smoke",
        "-TaskId",
        "task-smoke",
        "-Role",
        "researcher",
        "-Scope",
        "AGENTS.md",
        "-ArtifactRoot",
        str(artifact_root),
        "-SessionMode",
        "PrimaryReuse",
        "-SessionKey",
        "smoke",
        "-DryRun",
    ]
    hook_text = (
        "export CODEX_GROK_CHILD_THREAD=1; "
        f'"{script.as_posix()}" '
        f'-TaskFile "{task_file.as_posix()}" '
        "-WorkflowId wf-smoke -TaskId task-smoke -Role researcher -Scope AGENTS.md "
        f'-ArtifactRoot "{artifact_root.as_posix()}" '
        "-SessionMode PrimaryReuse -SessionKey smoke -DryRun"
    )
    return argv, hook_text


def test_build_project_smoke_runs_hook_gate_and_delegate_dry_run() -> None:
    plugin_root, workflow_root, project_root = reset_smoke_project()
    config = hooks_config(plugin_root)

    session_output = run_hook(
        plugin_root,
        project_root,
        config,
        "SessionStart",
        {"hook_event_name": "SessionStart", "source": "startup"},
    )
    session_context = session_output["hookSpecificOutput"]["additionalContext"]
    assert "<EXTREMELY_IMPORTANT>" in session_context
    assert "Below is the full content of your 'codex-with-grok' skill" in session_context
    assert "## Core Contract" in session_context

    prompt_output = run_hook(
        plugin_root,
        project_root,
        config,
        "UserPromptSubmit",
        {"hook_event_name": "UserPromptSubmit", "prompt": "请开启子代理并行委派两个 worker 处理"},
    )
    assert "delegate_to_grok" in prompt_output["hookSpecificOutput"]["additionalContext"]

    blocked = run_hook(
        plugin_root,
        project_root,
        config,
        "PreToolUse",
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "grok -p \"do delegated work\""},
        },
    )
    assert blocked["hookSpecificOutput"]["permissionDecision"] == "deny"

    task_dir = project_root / ".codex" / "codex_with_grok" / "tasks" / "20260514"
    task_dir.mkdir(parents=True)
    task_file = task_dir / "120000000-smoke-task.md"
    task_file.write_text(
        compliant_task("Inspect this fake project and report the routing contract. Do not modify files."),
        encoding="utf-8",
    )
    artifact_root = project_root / ".codex" / "codex_with_grok" / "grok-delegate"
    argv, hook_text = delegate_command(workflow_root, task_file, artifact_root)

    allowed = run_hook(
        plugin_root,
        project_root,
        config,
        "PreToolUse",
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": hook_text},
        },
    )
    assert allowed == {}

    env = os.environ.copy()
    env["CODEX_GROK_CHILD_THREAD"] = "1"
    result = subprocess.run(
        argv,
        cwd=project_root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Dry run enabled; Grok CLI was not invoked." in result.stdout
    assert list(artifact_root.glob("grok_*.md"))
    assert list(artifact_root.glob("status_*.json"))


def test_hook_command_runs_with_codex_plugin_root_only() -> None:
    plugin_root, _workflow_root, project_root = reset_smoke_project()
    config = hooks_config(plugin_root)

    output = run_hook(
        plugin_root,
        project_root,
        config,
        "SessionStart",
        {"hook_event_name": "SessionStart", "source": "startup"},
        root_env="CODEX_PLUGIN_ROOT",
    )

    assert "codex-with-grok" in output["hookSpecificOutput"]["additionalContext"]
