"""Tests for the T3 orchestration v2 shell aggregate projection."""

from v2_fixtures import request, running, subagent, v2_thread

from custom_components.t3code.metrics import (
    combine_shell_metrics,
    pending_request_type,
    run_activity,
    shell_metrics,
    terminal_run,
    thread_events,
)


def test_shell_metrics_counts_v2_activity_attention_and_subagents() -> None:
    threads = {
        "t1": running("t1"),
        "t2": v2_thread(
            "t2",
            status="waiting",
            activityRunStatus="waiting",
            pendingRuntimeRequest=request("command"),
        ),
        "t3": v2_thread("t3", pendingRuntimeRequest=request("user_input")),
        "t4": v2_thread("t4", status="failed", lastError="boom"),
        "t5": v2_thread("t5", status="idle", settledAt="2026-10-30T12:00:00Z"),
        "t6": v2_thread("t6", status="queued", activityRunStatus=None),
        "s1": subagent(
            "s1",
            status="running",
            activityRunStatus="running",
            pendingRuntimeRequest=request("file-change"),
        ),
        "s2": subagent("s2"),
        "gone": v2_thread("gone", deletedAt="2026-10-30T12:00:00Z"),
    }
    archived = {"a1": v2_thread("a1", archivedAt="2026-10-29T00:00:00Z")}

    assert shell_metrics(threads, archived) == {
        "threads": 6,
        "running": 2,
        "waiting": 1,
        "pending_approvals": 2,
        "pending_input": 1,
        "failed": 1,
        "settled": 1,
        "subagent_threads": 2,
        "subagents_running": 1,
        "archived_threads": 1,
    }


def test_run_activity_falls_back_to_status_when_activity_is_absent() -> None:
    thread = v2_thread(status="starting")
    del thread["activityRunStatus"]

    assert run_activity(thread) == "starting"
    assert run_activity(v2_thread(status="completed")) is None


def test_pending_request_kinds_match_t3_web_client() -> None:
    for kind in (
        "command",
        "file-read",
        "file-change",
        "mcp-elicitation",
        "permission",
    ):
        assert pending_request_type(v2_thread(pendingRuntimeRequest=request(kind))) == (
            "approval"
        )
    assert (
        pending_request_type(v2_thread(pendingRuntimeRequest=request("auth_refresh")))
        is None
    )
    assert (
        pending_request_type(v2_thread(pendingRuntimeRequest=request("user_input")))
        == "user_input"
    )
    non_blocking = request("user_input", blocking=False)
    assert pending_request_type(running(pendingRuntimeRequest=non_blocking)) is None
    assert pending_request_type(v2_thread(pendingRuntimeRequest=non_blocking)) == (
        "user_input"
    )


def test_terminal_run_requires_finished_status_and_run_id() -> None:
    assert terminal_run(v2_thread()) == ("run:thread:t1:ordinal:1", "completed")
    assert terminal_run(running()) is None
    assert terminal_run(v2_thread(status="idle")) is None
    assert terminal_run(v2_thread(latestRunId=None)) is None


def test_thread_events_detect_requests_and_finished_runs_once() -> None:
    approval = running(pendingRuntimeRequest=request("command"))
    assert thread_events(None, None, approval) == ("approval_required",)
    assert thread_events(("r1", "approval"), None, approval) == ()

    finished = v2_thread()
    assert thread_events(None, None, finished) == ("run_finished",)
    assert thread_events(None, "run:thread:t1:ordinal:1", finished) == ()

    failed = v2_thread(status="failed", lastError="boom")
    assert thread_events(None, None, failed) == ("run_failed",)


def test_thread_events_record_history_of_unknown_threads_silently() -> None:
    assert thread_events(None, None, v2_thread(), known_thread=False) == ()
    new_request = v2_thread(pendingRuntimeRequest=request("user_input"))
    assert thread_events(None, None, new_request, known_thread=False) == (
        "user_input_required",
    )


def test_combine_metrics_sums_counts_across_environments() -> None:
    first = shell_metrics({"one": running("one")})
    second = shell_metrics(
        {"two": v2_thread("two", pendingRuntimeRequest=request("command"))}
    )

    combined = combine_shell_metrics([first, second])

    assert combined["running"] == 1
    assert combined["pending_approvals"] == 1
    assert combined["threads"] == 2
