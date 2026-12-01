"""Stream/snapshot projection and event de-duplication for protocol v2."""

from typing import Any

import pytest
from v2_fixtures import request, running, subagent, v2_thread

from custom_components.t3code.errors import T3ClientError
from custom_components.t3code.shell_state import ShellState

PROJECT = {"id": "p1", "title": "Home lab", "workspaceRoot": "/srv/home-lab"}


def snapshot(sequence: int, *threads: dict[str, Any], archived=()) -> dict[str, Any]:
    return {
        "schemaVersion": 2,
        "snapshotSequence": sequence,
        "threads": list(threads),
        "archivedThreads": list(archived),
        "projects": [PROJECT],
    }


def updated(sequence: int, thread: dict[str, Any], location: str = "active"):
    return {
        "kind": "thread.updated",
        "sequence": sequence,
        "location": location,
        "thread": thread,
    }


def baseline(*threads: dict[str, Any]) -> ShellState:
    state = ShellState()
    changed, events = state.apply_snapshot(snapshot(10, *threads))
    assert changed and events == []
    return state


def test_first_snapshot_is_silent_baseline_even_with_pending_work() -> None:
    state = baseline(
        v2_thread("t1", pendingRuntimeRequest=request("command")),
        v2_thread("t2", status="failed", lastError="boom"),
    )

    assert state.metrics()["pending_approvals"] == 1
    assert state.metrics()["failed"] == 1
    assert state.projects["p1"]["title"] == "Home lab"


def test_run_finished_event_carries_thread_project_and_run_details() -> None:
    state = baseline(running("t1"))

    changed, events = state.apply_items([updated(11, v2_thread("t1"))])

    assert changed
    assert [event_type for event_type, _ in events] == ["run_finished"]
    data = events[0][1]
    assert data["thread_id"] == "t1"
    assert data["thread_title"] == "Thread t1"
    assert data["project_name"] == "Home lab"
    assert data["run_id"] == "run:thread:t1:ordinal:1"
    assert data["run_status"] == "completed"
    assert data["is_subagent"] is False


def test_run_failed_event_includes_error_text() -> None:
    state = baseline(running("t1"))
    failed = v2_thread(
        "t1",
        status="failed",
        lastError="Provider quota exhausted",
        lastErrorClass="usage_limit",
        lastErrorCode="rate_limited",
    )

    _, events = state.apply_items([updated(11, failed)])

    assert [event_type for event_type, _ in events] == ["run_failed"]
    assert events[0][1]["error"] == "Provider quota exhausted"
    assert events[0][1]["error_class"] == "usage_limit"
    assert events[0][1]["error_code"] == "rate_limited"


def test_replayed_updates_and_snapshots_do_not_duplicate_events() -> None:
    state = baseline(running("t1"))
    _, first = state.apply_items([updated(11, v2_thread("t1"))])
    # Same run seen again through a later update, a poll, and a reconnect.
    _, again = state.apply_items([updated(12, v2_thread("t1", title="Renamed"))])
    _, polled = state.apply_snapshot(snapshot(13, v2_thread("t1")))
    _, stale = state.apply_items([updated(11, v2_thread("t1"))])

    assert [event_type for event_type, _ in first] == ["run_finished"]
    assert again == polled == stale == []


def test_poll_snapshot_announces_transition_the_stream_missed_once() -> None:
    state = baseline(running("t1"))

    _, polled = state.apply_snapshot(snapshot(20, v2_thread("t1")))
    # The stream catches up afterwards with the same transition.
    _, streamed = state.apply_items([updated(21, v2_thread("t1"))])

    assert [event_type for event_type, _ in polled] == ["run_finished"]
    assert streamed == []


def test_next_run_of_same_thread_fires_again() -> None:
    state = baseline(v2_thread("t1"))
    second_run = "run:thread:t1:ordinal:2"

    _, started = state.apply_items(
        [updated(11, running("t1", latestRunId=second_run, activeRunId=second_run))]
    )
    _, finished = state.apply_items(
        [updated(12, v2_thread("t1", latestRunId=second_run))]
    )

    assert started == []
    assert [event_type for event_type, _ in finished] == ["run_finished"]


def test_approval_and_input_requests_fire_once_per_request_id() -> None:
    state = baseline(running("t1"))
    waiting = running("t1", status="waiting", activityRunStatus="waiting")

    _, approval = state.apply_items(
        [updated(11, {**waiting, "pendingRuntimeRequest": request("command", "r1")})]
    )
    _, repeat = state.apply_items(
        [updated(12, {**waiting, "pendingRuntimeRequest": request("command", "r1")})]
    )
    _, user_input = state.apply_items(
        [updated(13, {**waiting, "pendingRuntimeRequest": request("user_input", "r2")})]
    )
    _, auth = state.apply_items(
        [
            updated(
                14, {**waiting, "pendingRuntimeRequest": request("auth_refresh", "r3")}
            )
        ]
    )

    assert [event_type for event_type, _ in approval] == ["approval_required"]
    assert approval[0][1]["request_kind"] == "command"
    assert repeat == []
    assert [event_type for event_type, _ in user_input] == ["user_input_required"]
    assert auth == []


def test_subagent_events_are_flagged_with_parent() -> None:
    state = baseline(
        running("t1"),
        subagent(
            "s1",
            status="running",
            activityRunStatus="running",
            latestRunCompletedAt=None,
        ),
    )

    _, events = state.apply_items([updated(11, subagent("s1"))])

    assert events[0][0] == "run_finished"
    assert events[0][1]["is_subagent"] is True
    assert events[0][1]["parent_thread_id"] == "t1"


def test_unknown_thread_arriving_finished_is_recorded_without_event() -> None:
    state = baseline()

    _, events = state.apply_items([updated(11, v2_thread("t9"), "archive")])

    assert events == []
    assert "t9" in state.archived_threads
    assert state.metrics()["archived_threads"] == 1


def test_locations_move_threads_between_active_and_archive() -> None:
    state = baseline(v2_thread("t1"))

    state.apply_items([updated(11, v2_thread("t1"), "archive")])
    assert "t1" not in state.threads and "t1" in state.archived_threads

    state.apply_items([updated(12, v2_thread("t1"))])
    assert "t1" in state.threads and "t1" not in state.archived_threads

    state.apply_items(
        [
            {
                "kind": "thread.removed",
                "sequence": 13,
                "location": "active",
                "threadId": "t1",
            }
        ]
    )
    assert state.threads == {}


def test_repository_identity_snapshot_patches_projects_without_dropping_threads() -> (
    None
):
    state = baseline(running("t1"), subagent("s1"))
    patched = {**PROJECT, "repositoryIdentity": {"canonicalKey": "github.com/x/y"}}

    changed, events = state.apply_items(
        [
            {
                "kind": "snapshot",
                "snapshot": {
                    "schemaVersion": 2,
                    "snapshotSequence": 10,
                    "threads": [],
                    "archivedThreads": [],
                    "projects": [patched],
                },
                "resolvedRepositoryIdentityRoots": ["/srv/home-lab"],
            },
            {"kind": "synchronized"},
        ]
    )

    assert changed and events == []
    assert set(state.threads) == {"t1", "s1"}
    assert state.projects["p1"]["repositoryIdentity"] == {
        "canonicalKey": "github.com/x/y"
    }


def test_project_updates_and_removals_apply() -> None:
    state = baseline()

    state.apply_items(
        [
            {
                "kind": "project.updated",
                "sequence": 11,
                "project": {**PROJECT, "title": "New"},
            }
        ]
    )
    assert state.projects["p1"]["title"] == "New"
    state.apply_items([{"kind": "project.removed", "sequence": 12, "projectId": "p1"}])
    assert state.projects == {}


def test_older_snapshot_is_ignored_and_invalid_snapshot_rejected() -> None:
    state = baseline(v2_thread("t1"))

    assert state.apply_snapshot(snapshot(5)) == (False, [])
    assert "t1" in state.threads
    with pytest.raises(T3ClientError):
        state.apply_snapshot({"snapshotSequence": 11})
