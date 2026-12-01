"""Pure shell-state projection helpers for T3 orchestration protocol v2."""

from __future__ import annotations

from typing import Any

from .const import ACTIVE_RUN_STATUSES, TERMINAL_RUN_STATUSES

METRIC_KEYS = (
    "threads",
    "running",
    "waiting",
    "pending_approvals",
    "pending_input",
    "failed",
    "settled",
    "subagent_threads",
    "subagents_running",
    "archived_threads",
)


def is_subagent(thread: dict[str, Any]) -> bool:
    """Whether T3 spawned this thread as a subagent of another thread."""
    lineage = thread.get("lineage")
    return (
        isinstance(lineage, dict) and lineage.get("relationshipToParent") == "subagent"
    )


def run_activity(thread: dict[str, Any]) -> str | None:
    """Return the live run phase (preparing/queued/starting/running/waiting) or None.

    v2 threads carry ``activityRunStatus`` when the server tracks live activity;
    older v2 payloads may omit it, in which case ``status`` is authoritative.
    """
    activity = thread.get("activityRunStatus")
    if isinstance(activity, str) and activity in ACTIVE_RUN_STATUSES:
        return activity
    status = thread.get("status")
    if status == "queued":
        return "queued"
    if "activityRunStatus" not in thread and status in ACTIVE_RUN_STATUSES:
        return status
    return None


def pending_request_type(thread: dict[str, Any]) -> str | None:
    """Classify a thread's pending runtime request as approval, user_input, or None.

    Mirrors the T3 web client: ``auth_refresh`` is not user-facing, ``user_input``
    is input (unless non-blocking while the run is still active), and every
    other kind (command, file-read, file-change, permission, ...) is an approval.
    """
    request = thread.get("pendingRuntimeRequest")
    if not isinstance(request, dict):
        return None
    kind = request.get("kind")
    if kind == "auth_refresh":
        return None
    if kind == "user_input":
        if request.get("blocking") is False and run_activity(thread) in (
            "preparing",
            "starting",
            "running",
        ):
            return None
        return "user_input"
    return "approval"


def terminal_run(thread: dict[str, Any]) -> tuple[str, str] | None:
    """Return ``(run_id, status)`` when the thread's latest run has finished."""
    run_id = thread.get("latestRunId")
    status = thread.get("status")
    if not isinstance(run_id, str) or status not in TERMINAL_RUN_STATUSES:
        return None
    if run_activity(thread) is not None:
        return None
    return run_id, status


def shell_metrics(
    threads: dict[str, dict[str, Any]],
    archived_threads: dict[str, dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Calculate aggregate counters from the visible shell threads.

    Top-level counters exclude subagents; attention counters (approvals, input,
    failed) include them since a blocked subagent also blocks its parent.
    """
    metrics = dict.fromkeys(METRIC_KEYS, 0)
    for thread in threads.values():
        if thread.get("deletedAt") is not None:
            continue
        activity = run_activity(thread)
        if is_subagent(thread):
            metrics["subagent_threads"] += 1
            if activity is not None:
                metrics["subagents_running"] += 1
        else:
            metrics["threads"] += 1
            if activity == "waiting":
                metrics["waiting"] += 1
            elif activity is not None:
                metrics["running"] += 1
            if thread.get("settledAt") is not None:
                metrics["settled"] += 1
        request_type = pending_request_type(thread)
        if request_type == "approval":
            metrics["pending_approvals"] += 1
        elif request_type == "user_input":
            metrics["pending_input"] += 1
        if thread.get("status") == "failed":
            metrics["failed"] += 1
    metrics["archived_threads"] = sum(
        1
        for thread in (archived_threads or {}).values()
        if thread.get("deletedAt") is None
    )
    return metrics


def combine_shell_metrics(
    metrics_by_environment: list[dict[str, int]],
) -> dict[str, int]:
    """Sum the same shell counters across selected environments."""
    if not metrics_by_environment:
        return shell_metrics({})
    return {
        key: sum(metrics.get(key, 0) for metrics in metrics_by_environment)
        for key in metrics_by_environment[0]
    }


def request_marker(thread: dict[str, Any]) -> tuple[str, str] | None:
    """Identify the pending request that was (or would be) announced."""
    request_type = pending_request_type(thread)
    if request_type is None:
        return None
    request = thread["pendingRuntimeRequest"]
    return str(request.get("id")), request_type


def thread_events(
    previous_request: tuple[str, str] | None,
    previous_run: str | None,
    thread: dict[str, Any],
    *,
    known_thread: bool = True,
) -> tuple[str, ...]:
    """Identify pending-request and finished-run transitions for one thread.

    ``previous_request`` / ``previous_run`` are the markers last recorded for this
    thread, so replaying the same state (snapshot, reconnect) never re-fires.
    Runs of threads seen for the first time are recorded without an event, since
    an already-finished run on an unknown thread is history, not a transition.
    """
    events: list[str] = []
    marker = request_marker(thread)
    if marker is not None and marker != previous_request:
        events.append(
            "approval_required" if marker[1] == "approval" else "user_input_required"
        )
    finished = terminal_run(thread)
    if known_thread and finished is not None and finished[0] != previous_run:
        events.append("run_failed" if finished[1] == "failed" else "run_finished")
    return tuple(events)
