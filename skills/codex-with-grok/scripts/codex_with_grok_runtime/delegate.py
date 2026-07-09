from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .common import ARTIFACT_SCHEMA_VERSION, CHILD_MARKER_NAME, CHILD_MARKER_VALUE, INVOCATION_CONTRACT, DelegateError, now_iso
from .grok_cli import GrokCliResult, failure_summary, run_grok_cli
from .io_utils import read_text, test_path_writable, write_json, write_text
from .locks import FileLock, acquire_file_lock
from .paths import project_artifact_root, repo_root, user_artifact_root, workflow_relative_path, workflow_root
from .prompts import build_prompt
from .reports import get_output_resolution, path_has_required_report_headings
from .sessions import SessionLease, acquire_session_lease, effective_session_key, normalize_delegate_list, release_session_lease, safe_session_key, task_fingerprint
from .task_contract import validate_task_file_contract
from .workflow import normalize_role, safe_task_id, update_workflow_record, workflow_path


RUNNER_TYPE = "grok_cli"


@dataclasses.dataclass(frozen=True)
class DelegateArtifactPaths:
    artifact_root: Path
    artifact_root_fallback_reason: str | None
    output_path: Path
    status_path: Path
    config_path: Path
    prompt_path: Path
    raw_stream_path: Path
    trace_path: Path
    workflow_file_path: Path
    lock_path: Path
    run_id: str


def startup_failure_report(message: str, role: str = "reviewer") -> str:
    summary = f"STARTUP_FAILURE: {message}"
    return f"""Status
FAIL

Role
{role}

Summary
The delegate run did not reach Grok CLI execution.

Changed Files
None

Verification
- not run; delegate startup failed before worker execution

Findings
- Delegate worker failed before Grok CLI execution started.
- Startup failure: {message}

Final Result
FAIL
{summary}

Risks Or Follow-ups
- Retry only after the startup blocker is resolved.
"""


def dry_run_report(run_id: str, prompt_path: Path, role: str) -> str:
    return f"""Status
DONE

Role
{role}

Summary
Delegate dry run completed without executing Grok CLI.

Changed Files
None

Verification
- dry-run artifact generation completed for RunId {run_id}

Findings
- Dry run enabled; Grok CLI was not invoked.
- Delegate prompt and audit artifacts were generated for inspection.

Final Result
DONE

Risks Or Follow-ups
- Inspect the generated prompt before running without -DryRun if needed: {prompt_path}
"""


def structured_failure_report(role: str, summary: str) -> str:
    return f"""Status
FAIL

Role
{role}

Summary
Grok CLI did not complete the delegated task successfully.

Changed Files
Unknown; inspect repository diff before accepting any file-level conclusions.

Verification
- not completed by wrapper; Grok CLI exited before a trustworthy successful report was produced

Findings
- {summary}

Final Result
FAIL

Risks Or Follow-ups
- Resolve the Grok CLI failure, then rerun the delegated task.
"""


def unusable_artifact_root_error(artifact_root: Path, exc: Exception) -> DelegateError:
    return DelegateError(
        "Artifact root is not writable: "
        f"{artifact_root}. Fix directory permissions, remove blocking files, or pass -ArtifactRoot <writable-directory>. "
        "If the Codex child thread is sandbox-blocked, use the trusted local terminal fallback. "
        "Do not continue the delegated task in the main thread without delegate artifacts. "
        f"Cause: {exc}"
    )


def unusable_delegate_path_error(path: Path, artifact_root: Path, exc: Exception) -> DelegateError:
    with contextlib.suppress(Exception):
        if path.resolve().parent == artifact_root.resolve():
            return unusable_artifact_root_error(artifact_root, exc)
    return DelegateError(
        "Delegate output path is not writable: "
        f"{path}. Fix directory permissions or pass -OutputPath <writable-file>. "
        "Do not continue the delegated task in the main thread without delegate artifacts. "
        f"Cause: {exc}"
    )


def ensure_artifact_root_writable(artifact_root: Path) -> None:
    try:
        artifact_root.mkdir(parents=True, exist_ok=True)
        test_path_writable(artifact_root / ".root_write_probe")
    except (OSError, DelegateError) as exc:
        raise unusable_artifact_root_error(artifact_root, exc) from exc


def build_artifact_paths(ns: argparse.Namespace, root: Path, workflow_id: str) -> DelegateArtifactPaths:
    artifact_root_fallback_reason = None
    if ns.artifact_root:
        artifact_root = Path(ns.artifact_root).resolve()
        ensure_artifact_root_writable(artifact_root)
    else:
        artifact_root = project_artifact_root(root)
        try:
            ensure_artifact_root_writable(artifact_root)
        except DelegateError as exc:
            artifact_root_fallback_reason = str(exc)
            fallback_root = user_artifact_root(root)
            ensure_artifact_root_writable(fallback_root)
            print(f"WARNING: Default artifact root is not writable; using user artifact root: {fallback_root}", file=sys.stderr)
            artifact_root = fallback_root
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    run_id = f"{timestamp}_{uuid.uuid4().hex[:8]}"
    output_path = Path(ns.output_path).resolve() if ns.output_path else (artifact_root / f"grok_{run_id}.md").resolve()
    return DelegateArtifactPaths(
        artifact_root=artifact_root,
        artifact_root_fallback_reason=artifact_root_fallback_reason,
        output_path=output_path,
        status_path=artifact_root / f"status_{run_id}.json",
        config_path=artifact_root / f"config_{run_id}.json",
        prompt_path=artifact_root / f"prompt_{run_id}.md",
        raw_stream_path=artifact_root / f"stream_{run_id}.jsonl",
        trace_path=artifact_root / f"trace_{run_id}.log",
        workflow_file_path=workflow_path(artifact_root, workflow_id),
        lock_path=artifact_root / "delegate.lock",
        run_id=run_id,
    )


def complete_dry_run(paths: DelegateArtifactPaths, status: dict[str, Any], config: dict[str, Any], lease: SessionLease, role: str) -> None:
    write_text(paths.output_path, dry_run_report(paths.run_id, paths.prompt_path, role))
    write_text(paths.raw_stream_path, "")
    write_text(paths.trace_path, f"[dry-run] Grok CLI was not invoked for run {paths.run_id}\n")
    attempt = {
        "attempt": 1,
        "sessionId": lease.session_id,
        "resume": lease.resume,
        "retryReason": None,
        "exitCode": 0,
        "sawAssistantText": False,
        "sawResultSuccess": True,
        "capturedFinalResult": True,
        "dryRun": True,
        "runnerType": RUNNER_TYPE,
    }
    status.update({"attemptCount": 1, "retryCount": 0, "attempts": [attempt], "status": "completed", "exitCode": 0, "outputBytes": paths.output_path.stat().st_size})
    config.update({"initialSessionId": lease.session_id, "initialResume": lease.resume, "attemptCount": 1, "retryCount": 0})
    write_json(paths.config_path, config)
    write_json(paths.status_path, status)


def complete_startup_failure(
    failure_message: str,
    config_path: Path,
    status_path: Path,
    output_path: Path,
    raw_stream_path: Path,
    trace_path: Path,
    config: dict[str, Any],
    status: dict[str, Any],
) -> None:
    failure = f"STARTUP_FAILURE: {failure_message}"
    write_text(output_path, startup_failure_report(failure_message, str(config.get("role") or "reviewer")))
    if not raw_stream_path.exists():
        write_text(raw_stream_path, "")
    if not trace_path.exists():
        write_text(trace_path, f"[startup-failure] {failure_message}\n")
    attempt = {
        "attempt": 1,
        "sessionId": "",
        "resume": False,
        "retryReason": None,
        "exitCode": 1,
        "sawAssistantText": False,
        "sawResultSuccess": False,
        "capturedFinalResult": True,
        "runnerType": RUNNER_TYPE,
    }
    status.update(
        {
            "status": "failed",
            "outputBytes": output_path.stat().st_size,
            "exitCode": 1,
            "attemptCount": 1,
            "retryCount": 0,
            "failureDisposition": "NEED_HUMAN_INTERVENTION",
            "failureSummary": failure,
            "attempts": [attempt],
        }
    )
    config.update(
        {
            "initialSessionId": "",
            "initialResume": False,
            "sessionId": "",
            "resume": False,
            "attemptCount": 1,
            "retryCount": 0,
            "failureDisposition": "NEED_HUMAN_INTERVENTION",
            "failureSummary": failure,
        }
    )
    write_json(config_path, config)
    write_json(status_path, status)


def write_grok_stream(raw_stream_path: Path, trace_path: Path, result: GrokCliResult, attempt: int) -> int:
    lines_written = 0
    with raw_stream_path.open("a", encoding="utf-8") as raw_handle:
        for label, text in (("stdout", result.stdout), ("stderr", result.stderr)):
            for line in text.splitlines():
                if line.strip():
                    raw_handle.write(json.dumps({"attempt": attempt, "stream": label, "text": line}, ensure_ascii=False) + "\n")
                    lines_written += 1
    with trace_path.open("a", encoding="utf-8") as trace_handle:
        trace_handle.write(f"[attempt] {attempt} command={' '.join(result.command)} exit={result.exit_code} timeout={result.timed_out}\n")
        if result.stderr.strip():
            trace_handle.write("[stderr]\n")
            trace_handle.write(result.stderr.strip() + "\n")
    return lines_written


def run_delegate(ns: argparse.Namespace) -> int:
    if os.environ.get(CHILD_MARKER_NAME) != CHILD_MARKER_VALUE:
        raise DelegateError(
            f"delegate_to_grok may only run inside a Codex spawn_agent child thread. Missing required child-thread marker '{CHILD_MARKER_NAME}={CHILD_MARKER_VALUE}'. Main-thread/direct invocation is forbidden."
        )
    task_file = Path(ns.task_file)
    if not task_file.exists():
        raise DelegateError(f"Task file was not found: {task_file}")
    task_text = read_text(task_file)
    if not task_text.strip():
        raise DelegateError("Task text cannot be empty.")
    validate_task_file_contract(task_text)
    if str(ns.role).lower() == "reviewer" and (not ns.review_for_task_id or not ns.review_kind):
        raise DelegateError("Reviewer runs must pass -ReviewForTaskId and -ReviewKind.")

    root = repo_root()
    entry_path = workflow_root() / "CODEX_WITH_GROK.md"
    if not entry_path.exists():
        raise DelegateError(f"Missing workflow entry document: {entry_path}")

    workflow_id = ns.workflow_id.strip()
    task_id = safe_task_id(ns.task_id)
    role = normalize_role(ns.role)
    mode = role
    scope = normalize_delegate_list(ns.scope)
    tests = normalize_delegate_list(ns.tests)
    depends_on = [safe_task_id(item) for item in normalize_delegate_list(ns.depends_on)]
    key = effective_session_key(ns.session_key)
    safe_key = safe_session_key(key)
    paths = build_artifact_paths(ns, root, workflow_id)
    artifact_root = paths.artifact_root
    session_pools_root = artifact_root / "session-pools"
    session_state_path = session_pools_root / f"{safe_key}.json"
    session_state_lock_path = session_pools_root / f"{safe_key}.lock"
    effective_name = ns.name if ns.name else f"{ns.name_prefix}-{paths.run_id}"
    fingerprint = task_fingerprint(task_text, scope, tests, mode)

    for path in (paths.output_path, paths.status_path, paths.config_path, paths.raw_stream_path, paths.trace_path):
        try:
            test_path_writable(path)
        except DelegateError as exc:
            raise unusable_delegate_path_error(path, artifact_root, exc) from exc

    config: dict[str, Any] = {
        "artifactSchema": ARTIFACT_SCHEMA_VERSION,
        "invocationContract": INVOCATION_CONTRACT,
        "childThreadMarkerName": CHILD_MARKER_NAME,
        "childThreadMarkerValidated": True,
        "runId": paths.run_id,
        "workflowId": workflow_id,
        "taskId": task_id,
        "role": role,
        "runnerType": RUNNER_TYPE,
        "repoRoot": str(root),
        "workflowRoot": str(workflow_root()),
        "workflowRelativePath": workflow_relative_path(),
        "artifactRoot": str(artifact_root),
        "artifactRootFallbackReason": paths.artifact_root_fallback_reason,
        "mode": mode,
        "scope": scope,
        "tests": tests,
        "dependsOn": depends_on,
        "model": ns.model,
        "sessionName": effective_name,
        "sessionMode": ns.session_mode,
        "sessionKey": key,
        "sessionStatePath": str(session_state_path),
        "sessionStateLockPath": str(session_state_lock_path),
        "promptPath": str(paths.prompt_path),
        "outputPath": str(paths.output_path),
        "statusPath": str(paths.status_path),
        "rawStreamPath": str(paths.raw_stream_path),
        "tracePath": str(paths.trace_path),
        "workflowPath": str(paths.workflow_file_path),
        "lockPath": str(paths.lock_path),
        "taskFile": str(task_file.resolve()),
        "reviewForTaskId": safe_task_id(ns.review_for_task_id) if ns.review_for_task_id else None,
        "reviewKind": ns.review_kind,
        "allowParallel": bool(ns.allow_parallel),
        "initialSessionId": None,
        "initialResume": None,
        "attemptCount": 0,
        "retryCount": 0,
        "maxRetryCount": int(ns.max_retry_count),
    }
    status: dict[str, Any] = {
        "artifactSchema": ARTIFACT_SCHEMA_VERSION,
        "invocationContract": INVOCATION_CONTRACT,
        "childThreadMarkerName": CHILD_MARKER_NAME,
        "childThreadMarkerValidated": True,
        "runId": paths.run_id,
        "workflowId": workflow_id,
        "taskId": task_id,
        "role": role,
        "runnerType": RUNNER_TYPE,
        "status": "starting",
        "pid": os.getpid(),
        "artifactRoot": str(artifact_root),
        "outputPath": str(paths.output_path),
        "promptPath": str(paths.prompt_path),
        "rawStreamPath": str(paths.raw_stream_path),
        "tracePath": str(paths.trace_path),
        "workflowPath": str(paths.workflow_file_path),
        "linesWritten": 0,
        "outputBytes": 0,
        "exitCode": None,
        "attemptCount": 0,
        "retryCount": 0,
        "maxRetryCount": int(ns.max_retry_count),
        "attempts": [],
    }
    prompt = build_prompt(
        root,
        paths.output_path,
        paths.run_id,
        mode,
        scope,
        tests,
        task_text,
        workflow_id=workflow_id,
        task_id=task_id,
        role=role,
        review_for_task_id=safe_task_id(ns.review_for_task_id) if ns.review_for_task_id else None,
        review_kind=ns.review_kind,
    )
    write_text(paths.prompt_path, prompt)
    write_json(paths.config_path, config)
    write_json(paths.status_path, status)

    delegate_lock: FileLock | None = None
    lease: SessionLease | None = None
    old_cwd = Path.cwd()
    try:
        if not ns.allow_parallel:
            def lock_message() -> str:
                holder = ""
                if paths.lock_path.exists():
                    with contextlib.suppress(Exception):
                        holder = read_text(paths.lock_path)
                return f"Another delegate_to_grok run is still active. Use -AllowParallel to bypass, or wait. Lock: {paths.lock_path}. Holder: {holder}"

            delegate_lock = acquire_file_lock(paths.lock_path, int(ns.lock_timeout_seconds), int(ns.lock_poll_milliseconds) / 1000, lock_message)
            delegate_lock.handle.seek(0)
            delegate_lock.handle.truncate(0)
            delegate_lock.handle.write(json.dumps({"runId": paths.run_id, "sessionName": effective_name, "pid": os.getpid(), "startedAt": now_iso(), "mode": mode}, ensure_ascii=False).encode("utf-8") + b"\n")
            delegate_lock.handle.flush()

        os.chdir(root)
        lease = acquire_session_lease(
            session_state_path,
            session_state_lock_path,
            key,
            ns.session_mode,
            paths.run_id,
            fingerprint,
            int(ns.session_lease_timeout_seconds),
            int(ns.session_lease_wait_seconds),
            bool(ns.reset_primary_session),
            bool(ns.reset_parallel_pool),
        )
        config.update({"sessionId": lease.session_id, "resume": lease.resume})
        write_json(paths.config_path, config)

        print(f"Delegating to Grok CLI: {os.environ.get('GROK_CLI_COMMAND', 'grok')}")
        print(f"RunId: {paths.run_id}")
        print(f"Session Name: {effective_name}")
        print(f"Session Mode: {ns.session_mode}")
        print(f"Session Key: {key}")
        print(f"Artifact Root: {artifact_root}")
        print(f"Grok Lease Id: {lease.session_id}")
        print(f"Prompt: {paths.prompt_path}")
        print(f"Output: {paths.output_path}")
        print(f"Status: {paths.status_path}")
        print(f"Trace: {paths.trace_path}")
        print(f"Raw Stream: {paths.raw_stream_path}")

        if ns.dry_run:
            print("Dry run enabled; Grok CLI was not invoked.")
            complete_dry_run(paths, status, config, lease, role)
            return 0

        status["status"] = "running"
        write_json(paths.status_path, status)
        prompt_text = read_text(paths.prompt_path)
        max_attempts = int(ns.max_retry_count) + 1
        retry_count = 0
        final_result: GrokCliResult | None = None
        final_text = ""
        failure_summary_text = ""
        output_resolution: dict[str, Any] | None = None
        paths.raw_stream_path.write_text("", encoding="utf-8")
        paths.trace_path.write_text("", encoding="utf-8")

        for attempt in range(1, max_attempts + 1):
            result = run_grok_cli(prompt_text, ns.model, str(root))
            final_result = result
            final_text = result.stdout.strip()
            lines_written = write_grok_stream(paths.raw_stream_path, paths.trace_path, result, attempt)
            status["linesWritten"] = int(status.get("linesWritten", 0)) + lines_written
            status["lastOutputAt"] = now_iso()
            status["attemptCount"] = attempt
            status["retryCount"] = retry_count
            saw_report = path_has_required_report_headings(paths.output_path) or path_has_required_report_headings_text(final_text)
            status["attempts"].append(
                {
                    "attempt": attempt,
                    "sessionId": lease.session_id,
                    "resume": lease.resume,
                    "retryReason": None,
                    "exitCode": result.exit_code,
                    "sawAssistantText": bool(final_text.strip()),
                    "sawResultSuccess": result.exit_code == 0,
                    "capturedFinalResult": saw_report,
                    "runnerType": RUNNER_TYPE,
                    "timedOut": result.timed_out,
                }
            )
            config["initialSessionId"] = config["initialSessionId"] or lease.session_id
            config["initialResume"] = bool(config["initialResume"] or lease.resume)
            config["attemptCount"] = attempt
            config["retryCount"] = retry_count
            write_json(paths.config_path, config)
            write_json(paths.status_path, status)

            output_resolution = get_output_resolution(final_text, paths.output_path, result.exit_code, result.exit_code == 0, saw_report)
            if result.exit_code == 0 and output_resolution["delegateSucceeded"]:
                break
            if attempt < max_attempts:
                retry_count += 1
                status["retryCount"] = retry_count
                status["lastRetryReason"] = "grok_cli_failed" if result.exit_code else "unstructured_success_report"
                status["attempts"][-1]["retryReason"] = status["lastRetryReason"]
                write_json(paths.status_path, status)
                continue
            failure_summary_text = failure_summary(result, attempt, int(ns.max_retry_count))

        if output_resolution is None:
            output_resolution = get_output_resolution(final_text, paths.output_path, -1, False, False)
        if output_resolution["shouldPersistFinalText"]:
            write_text(paths.output_path, str(output_resolution["persistedFinalText"]))
        elif final_result is not None:
            write_text(paths.output_path, structured_failure_report(role, failure_summary_text or failure_summary(final_result, status["attemptCount"], int(ns.max_retry_count))))
        elif not paths.output_path.exists():
            write_text(paths.output_path, structured_failure_report(role, "Grok CLI did not produce stdout."))

        output_has_report = path_has_required_report_headings(paths.output_path)
        exit_code = final_result.exit_code if final_result is not None else 1
        delegate_succeeded = bool(output_resolution["delegateSucceeded"]) and output_has_report
        status["outputBytes"] = paths.output_path.stat().st_size
        status["exitCode"] = exit_code
        status["retryCount"] = retry_count
        status["status"] = "completed" if delegate_succeeded else "failed"
        if output_has_report and status["attempts"]:
            status["attempts"][-1]["capturedFinalResult"] = True
        if not delegate_succeeded:
            summary = failure_summary_text
            if final_result is not None and not summary:
                summary = failure_summary(final_result, status["attemptCount"], int(ns.max_retry_count))
            status["failureDisposition"] = "NEED_HUMAN_INTERVENTION"
            status["failureSummary"] = summary or "Grok CLI failed without a detailed summary."
            config["failureDisposition"] = status["failureDisposition"]
            config["failureSummary"] = status["failureSummary"]
        write_json(paths.config_path, config)
        write_json(paths.status_path, status)

        if not delegate_succeeded:
            raise DelegateError(status.get("failureSummary") or "Grok CLI delegate failed.")
        return 0
    except Exception as exc:
        if lease is None:
            complete_startup_failure(str(exc), paths.config_path, paths.status_path, paths.output_path, paths.raw_stream_path, paths.trace_path, config, status)
        raise
    finally:
        with contextlib.suppress(Exception):
            update_workflow_record(
                artifact_root,
                workflow_id,
                task_id,
                role,
                scope,
                tests,
                depends_on,
                paths.run_id,
                paths.config_path,
                paths.status_path,
                paths.output_path,
                paths.prompt_path,
                paths.raw_stream_path,
                paths.trace_path,
                str(status.get("status") or "unknown"),
                safe_task_id(ns.review_for_task_id) if ns.review_for_task_id else None,
                ns.review_kind,
                runner_type=RUNNER_TYPE,
            )
        release_session_lease(session_state_path, session_state_lock_path, key, lease, paths.run_id, fingerprint)
        if delegate_lock is not None:
            delegate_lock.release(remove=True)
        os.chdir(old_cwd)


def path_has_required_report_headings_text(text: str) -> bool:
    from .reports import text_has_required_report_headings

    return text_has_required_report_headings(text)
