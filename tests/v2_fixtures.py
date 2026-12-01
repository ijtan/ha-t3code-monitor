"""Protocol-v2 shell thread factories shaped like T3 Code 0.1.5 data."""

from typing import Any


def v2_thread(thread_id: str = "t1", **overrides: Any) -> dict[str, Any]:
    """A protocol-v2 shell thread with the fields T3 Code 0.1.5 sends."""
    thread = {
        "id": thread_id,
        "projectId": "p1",
        "title": f"Thread {thread_id}",
        "lineage": {
            "parentThreadId": None,
            "relationshipToParent": None,
            "rootThreadId": thread_id,
        },
        "status": "completed",
        "activityRunStatus": None,
        "activeRunId": None,
        "latestRunId": f"run:thread:{thread_id}:ordinal:1",
        "latestRunStartedAt": "2026-10-30T11:49:57.034Z",
        "latestRunCompletedAt": "2026-10-30T11:52:10.805Z",
        "latestRunStopRequested": False,
        "pendingRuntimeRequest": None,
        "lastError": None,
        "lastErrorClass": None,
        "lastErrorCode": None,
        "usageLimitResetAt": None,
        "settledOverride": None,
        "settledAt": None,
        "archivedAt": None,
        "deletedAt": None,
    }
    thread.update(overrides)
    return thread


def running(thread_id: str = "t1", **overrides: Any) -> dict[str, Any]:
    return v2_thread(
        thread_id,
        **{
            "status": "running",
            "activityRunStatus": "running",
            "activeRunId": f"run:thread:{thread_id}:ordinal:1",
            "latestRunCompletedAt": None,
            **overrides,
        },
    )


def subagent(thread_id: str, **overrides: Any) -> dict[str, Any]:
    return v2_thread(
        thread_id,
        lineage={
            "parentThreadId": "t1",
            "relationshipToParent": "subagent",
            "rootThreadId": "t1",
        },
        **overrides,
    )


def request(kind: str, request_id: str = "r1", **extra: Any) -> dict[str, Any]:
    return {
        "id": request_id,
        "kind": kind,
        "createdAt": "2026-10-30T12:00:00Z",
        **extra,
    }
