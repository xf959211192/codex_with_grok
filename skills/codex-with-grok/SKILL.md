---
name: codex-with-grok
description: Force Codex with delegated worker routing for any child-agent, subagent, sub-agent, child-thread, subthread, delegation, worker-execution, 子代理, 子线程, 多代理, 委派, 派工, or 执行层 task; use this skill whenever Codex must plan, dispatch, review, or execute work through Grok child agents instead of default subagent behavior.
---

# Codex with Grok

## Core Rule

Use this skill as the mandatory entry point for every child-agent, subagent, sub-agent, child-thread, subthread, delegation, worker-execution, 子代理, 子线程, 多代理, 委派, 派工, or 执行层 request.

Do not satisfy a triggered request with default Codex subagent behavior, direct Grok CLI execution, direct `grok` execution, or direct main-thread execution of bundled delegate scripts.

## Workflow Contract

Read `CODEX_WITH_GROK.md` in this skill directory before using the workflow. Treat it as the human contract for Codex-authored prompts persisted as task files, workflow/task/run artifacts, role rules, review gates, and verification. Treat `contract.json` as the machine-readable source for trigger patterns, report headings, roles, status tokens, spawn metadata, and forbidden legacy arguments.

This skill is distributed through a plugin-managed installation. When invoking bundled scripts, run them from the target project's current working directory so `.codex/codex_with_grok` tasks and artifacts are written to that project, not to the plugin cache.

The required chain is always:

```text
Codex main thread -> Codex spawn_agent child thread -> delegate_to_grok.* -> Grok CLI
```

Codex writes the execution prompt; Grok executes it through delegate_to_grok.*. The prompt is persisted as a TaskFile so the workflow keeps audit artifacts, metadata, and validation instead of relying on hidden inline instructions.

Report-only workflow judgment can use `delegate_to_openai_compatible_report.*`; it must not execute shell tests, modify project files, or perform implementation work.

The installed plugin declares `./hooks/hooks.json` so Codex hosts with hooks enabled can inject this contract at session start, reinforce it on matching prompts, and deny supported non-compliant tool calls.

## Operating Method

Use this workflow as a staged control loop with a prompt-first worker experience, not as an unaudited prompt shortcut:

1. Design gate: clarify intent, constraints, success criteria, and acceptance evidence before dispatch.
2. Plan gate: write bounded Codex-authored execution prompts and persist them as task files with `Goal`, `Allowed Scope`, `Forbidden Actions`, `Acceptance Criteria`, `Verification`, and `Report Requirements`.
3. Task validation gate: run `validate_delegate_task.*` when preparing task files or when scope/review metadata is easy to get wrong.
4. Dispatch gate: use fresh child threads that inherit the main-thread model, set `reasoning_effort: medium`, and use `fork_context: false`.
5. Worker gate: the child thread must set `CODEX_GROK_CHILD_THREAD=1` before invoking `delegate_to_grok.*`.
6. Implementer gate: require test-first or verification-first evidence when changing behavior.
7. Review gate: review every implementation in two passes, spec compliance first, then code quality and regression risk.
8. Final-verifier gate: finish only after workflow-level verification confirms run artifacts, workflow artifacts, accepted review gates, final-verifier evidence, parallel scope safety, session continuity when relevant, and repository tests support acceptance.

Workers are context consumers, not decision owners. Codex main thread owns architecture, task boundaries, acceptance, rework decisions, and final delivery.

The Codex child thread must:

- Set `CODEX_GROK_CHILD_THREAD=1` before invoking the selected bundled delegate runner.
- Pass the Codex-authored execution prompt through `.codex/codex_with_grok/tasks/<yyyyMMdd>/<HHmmssfff>-<short-id>-<task-name>.md` with `-TaskFile`.
- Pass `-WorkflowId`, `-TaskId`, `-Role`, and `-SessionKey`.
- Avoid legacy inline `-Task`, legacy `-Mode`, and implicit session-key fallback.
- Keep changes inside the delegated scope and pass `-Scope` for any parallel writable work.
- Ensure any command passed through `-Tests` appears with an outcome in the worker's `Verification` report.

## Main Thread Duties

In the main Codex thread:

- Understand the user request, define scope, choose serial or parallel delegation, and review all worker results.
- Prefer serial execution when write scopes overlap or acceptance criteria are still unstable.
- Use parallel execution only for independent read-only tasks or writable tasks with explicit non-overlapping `-Scope` values.
- Do not run `grok` directly.
- Do not run bundled delegate scripts directly except when `CODEX_WITH_GROK.md` explicitly allows the trusted local terminal fallback.
- Verify each run with `verify_delegate_run.*` or `verify_delegate_artifacts.*`.
- Verify the whole workflow with `verify_delegate_workflow.*`; use `verify_delegate_chain.*` when validating primary/parallel session continuity.
- Reject implementer work until both `spec` and `quality` reviewer runs are accepted.
- Reject implementer workflows without an accepted `final-verifier` task.
- Reject parallel implementer runs whose writable scopes overlap.
- Do not summarize a worker as successful until the artifacts and the worker's verification evidence both support that claim.

## Worker Report Contract

Every worker must finish with these exact headings:

```text
Status
Role
Summary
Changed Files
Verification
Findings
Final Result
Risks Or Follow-ups
```

`Status` and `Final Result` must use the same token:

```text
DONE
DONE_WITH_CONCERNS
NEEDS_CONTEXT
BLOCKED
FAIL
```

`Role` must use one of:

```text
planner
implementer
researcher
reviewer
final-verifier
```

Verification must list commands actually run and their outcomes. A `DONE` report without concrete verification evidence is invalid. If verification is blocked, the worker must explain the blocker and whether it is unrelated to the delegated change.
