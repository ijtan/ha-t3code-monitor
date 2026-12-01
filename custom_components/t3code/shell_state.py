"""Pure per-environment projection of T3's v2 shell stream and its events."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .errors import T3ClientError
from .metrics import (
    is_subagent,
    request_marker,
    shell_metrics,
    terminal_run,
    thread_events,
)


@dataclass
class ShellState:
    """Active/archived threads, projects, and announced-event markers."""

    threads: dict[str, dict[str, Any]] = field(default_factory=dict)
    archived_threads: dict[str, dict[str, Any]] = field(default_factory=dict)
    projects: dict[str, dict[str, Any]] = field(default_factory=dict)
    sequence: int = 0
    # Last announced pending request and finished run per thread. They are kept
    # across snapshots so replayed state never produces duplicate events.
    request_markers: dict[str, tuple[str, str] | None] = field(default_factory=dict)
    run_markers: dict[str, str | None] = field(default_factory=dict)
    baselined: bool = False

    def metrics(self) -> dict[str, int]:
        """Counters for this environment's current projection."""
        return shell_metrics(self.threads, self.archived_threads)

    def apply_snapshot(
        self, snapshot: dict[str, Any]
    ) -> tuple[bool, list[tuple[str, dict[str, Any]]]]:
        """Replace the projection with a snapshot.

        The first snapshot is a silent baseline. Later snapshots (polling,
        reconnects) announce transitions the stream missed, deduplicated by the
        per-thread markers so nothing already announced fires again.
        """
        threads = snapshot.get("threads")
        if not isinstance(threads, list):
            raise T3ClientError("T3 Code returned an invalid shell snapshot")
        sequence = snapshot.get("snapshotSequence", self.sequence)
        if not isinstance(sequence, int):
            raise T3ClientError("T3 Code returned an invalid snapshot sequence")
        if sequence < self.sequence:
            return False, []
        active = _by_id(threads)
        archived_list = snapshot.get("archivedThreads")
        archived = (
            _by_id(archived_list)
            if isinstance(archived_list, list)
            else self.archived_threads
        )
        projects = snapshot.get("projects")
        if isinstance(projects, list):
            self.projects = _by_id(projects)
        events: list[tuple[str, dict[str, Any]]] = []
        for thread_id, thread in (*active.items(), *archived.items()):
            if self.baselined:
                events.extend(self._thread_events(thread))
            self._record(thread_id, thread)
        present = active.keys() | archived.keys()
        for markers in (self.request_markers, self.run_markers):
            for thread_id in markers.keys() - present:
                del markers[thread_id]
        self.threads = active
        self.archived_threads = archived
        self.sequence = sequence
        self.baselined = True
        return True, events

    def apply_items(
        self, items: list[dict[str, Any]]
    ) -> tuple[bool, list[tuple[str, dict[str, Any]]]]:
        """Apply one pushed chunk; return whether state changed and new events."""
        changed = False
        events: list[tuple[str, dict[str, Any]]] = []
        for item in items:
            kind = item.get("kind")
            if kind == "snapshot":
                snapshot = item.get("snapshot")
                if "resolvedRepositoryIdentityRoots" in item:
                    # Repository-identity refresh: T3 sends an otherwise empty
                    # snapshot whose projects patch the existing ones.
                    changed = self._merge_projects(snapshot) or changed
                elif isinstance(snapshot, dict):
                    snapshot_changed, snapshot_events = self.apply_snapshot(snapshot)
                    changed = snapshot_changed or changed
                    events.extend(snapshot_events)
                continue
            if kind == "synchronized":
                continue
            sequence = item.get("sequence")
            if isinstance(sequence, int):
                if sequence <= self.sequence:
                    continue
                self.sequence = sequence
            if kind == "thread.updated":
                thread = item.get("thread")
                if not isinstance(thread, dict) or not isinstance(
                    thread.get("id"), str
                ):
                    continue
                events.extend(self._upsert_thread(thread, item.get("location")))
            elif kind == "thread.removed":
                target = (
                    self.archived_threads
                    if item.get("location") == "archive"
                    else self.threads
                )
                target.pop(item.get("threadId"), None)
            elif kind == "project.updated":
                project = item.get("project")
                if not isinstance(project, dict) or not isinstance(
                    project.get("id"), str
                ):
                    continue
                self.projects[project["id"]] = project
            elif kind == "project.removed":
                self.projects.pop(item.get("projectId"), None)
            else:
                continue
            changed = True
        return changed, events

    def _merge_projects(self, snapshot: Any) -> bool:
        projects = snapshot.get("projects") if isinstance(snapshot, dict) else None
        if not isinstance(projects, list):
            return False
        self.projects.update(_by_id(projects))
        return True

    def event_data(self, thread: dict[str, Any]) -> dict[str, Any]:
        """Describe a thread for Home Assistant event payloads."""
        project = self.projects.get(thread.get("projectId"), {})
        request = thread.get("pendingRuntimeRequest")
        request = request if isinstance(request, dict) else {}
        lineage = thread.get("lineage")
        lineage = lineage if isinstance(lineage, dict) else {}
        return {
            "thread_id": thread.get("id"),
            "thread_title": thread.get("title"),
            "project_id": thread.get("projectId"),
            "project_name": project.get("title"),
            "is_subagent": is_subagent(thread),
            "parent_thread_id": lineage.get("parentThreadId"),
            "run_id": thread.get("latestRunId"),
            "run_status": thread.get("status"),
            "run_started_at": thread.get("latestRunStartedAt"),
            "run_completed_at": thread.get("latestRunCompletedAt"),
            "request_id": request.get("id"),
            "request_kind": request.get("kind"),
            "error": thread.get("lastError"),
            "error_class": thread.get("lastErrorClass"),
            "error_code": thread.get("lastErrorCode"),
            "usage_limit_reset_at": thread.get("usageLimitResetAt"),
        }

    def _upsert_thread(
        self, thread: dict[str, Any], location: Any
    ) -> list[tuple[str, dict[str, Any]]]:
        thread_id = thread["id"]
        events = self._thread_events(thread)
        if location == "archive":
            self.threads.pop(thread_id, None)
            self.archived_threads[thread_id] = thread
        else:
            self.archived_threads.pop(thread_id, None)
            self.threads[thread_id] = thread
        self._record(thread_id, thread)
        return events

    def _thread_events(
        self, thread: dict[str, Any]
    ) -> list[tuple[str, dict[str, Any]]]:
        thread_id = thread["id"]
        event_types = thread_events(
            self.request_markers.get(thread_id),
            self.run_markers.get(thread_id),
            thread,
            known_thread=thread_id in self.run_markers,
        )
        data = self.event_data(thread) if event_types else {}
        return [(event_type, data) for event_type in event_types]

    def _record(self, thread_id: str, thread: dict[str, Any]) -> None:
        self.request_markers[thread_id] = request_marker(thread)
        finished = terminal_run(thread)
        if finished is not None:
            self.run_markers[thread_id] = finished[0]
        else:
            self.run_markers.setdefault(thread_id, None)


def _by_id(values: list[Any]) -> dict[str, dict[str, Any]]:
    return {
        value["id"]: value
        for value in values
        if isinstance(value, dict) and isinstance(value.get("id"), str)
    }
