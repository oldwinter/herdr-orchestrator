from __future__ import annotations

import heapq
import time
from collections import Counter
from collections.abc import Callable, Mapping

from herdr_orchestrator.dashboard.observer import (
    HerdrObservation,
    HerdrObserver,
    QueueObservation,
    SqliteObserver,
)

TERMINAL_JOB_STATES = {"succeeded", "blocked", "failed"}
ACTIVE_AGENT_STATES = {"working", "blocked"}


class RuntimeProjector:
    def __init__(
        self,
        workflow: str,
        queue_observer: SqliteObserver,
        herdr_observer: HerdrObserver,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.workflow = workflow
        self.queue_observer = queue_observer
        self.herdr_observer = herdr_observer
        self.clock = clock

    def snapshot(self) -> dict[str, object]:
        observe_recent = getattr(self.queue_observer, "observe_recent", None)
        if callable(observe_recent):
            queue = observe_recent(receipt_limit=100)
        else:
            queue = self.queue_observer.observe()
        herdr = self.herdr_observer.observe()
        generated_at = self.clock()
        agents_by_name = {
            str(row["name"]): row for row in herdr.agents if isinstance(row.get("name"), str)
        }
        jobs = [self._project_job(row, agents_by_name, generated_at) for row in queue.jobs]
        attention = _attention(jobs, herdr, generated_at)
        counts = Counter(str(job["state"]) for job in jobs)
        summary = {
            "total": len(jobs),
            "pending": counts["pending"],
            "running": counts["running"],
            "blocked": counts["blocked"],
            "failed": counts["failed"],
            "succeeded": counts["succeeded"],
            "active_agents": sum(
                str(agent.get("agent_status")) in ACTIVE_AGENT_STATES for agent in herdr.agents
            ),
            "worktrees": sum(row.get("is_linked_worktree") is True for row in herdr.worktrees),
            "needs_attention": len(attention),
        }
        return {
            "schema_version": 1,
            "workflow": self.workflow,
            "generated_at": generated_at,
            "source_health": {
                "queue": "ok",
                "herdr": herdr.health,
                "herdr_error": herdr.error_code,
            },
            "summary": summary,
            "jobs": jobs,
            "attention": attention,
            "topology": _topology(herdr, self.workflow),
            "timeline": _timeline(queue, jobs),
        }

    def _project_job(
        self,
        row: Mapping[str, object],
        agents_by_name: Mapping[str, Mapping[str, object]],
        generated_at: float,
    ) -> dict[str, object]:
        agent_name = row.get("agent_name")
        agent = agents_by_name.get(agent_name) if type(agent_name) is str else None
        runtime = dict(agent) if agent is not None else None
        state = str(row["state"])
        drift: list[str] = []
        lease_until = row.get("lease_until")
        lease_deadline = (
            float(lease_until)
            if isinstance(lease_until, (int, float)) and not isinstance(lease_until, bool)
            else None
        )
        active_resume = (
            state == "blocked" and lease_deadline is not None and lease_deadline > generated_at
        )
        if state == "running" and runtime is None:
            drift.append("running_agent_missing")
        if (
            state in TERMINAL_JOB_STATES
            and not active_resume
            and runtime is not None
            and runtime.get("agent_status") == "working"
        ):
            drift.append("terminal_job_agent_working")
        herdr_workspace_id = row.get("herdr_workspace_id")
        if (
            herdr_workspace_id
            and runtime is not None
            and herdr_workspace_id != runtime.get("workspace_id")
        ):
            drift.append("workspace_mismatch")
        if (
            state in {"running", "blocked"}
            and lease_deadline is not None
            and lease_deadline <= generated_at
        ):
            drift.append("lease_expired")
        return {
            "id": _integer(row["id"]),
            "title": str(row["title"]),
            "harness": str(row["harness"]),
            "dedupe_key": str(row["dedupe_key"]),
            "placement": row.get("placement"),
            "state": state,
            "attempts": _integer(row["attempts"]),
            "max_attempts": _integer(row["max_attempts"]),
            "available_at": row.get("available_at"),
            "lease_until": lease_until,
            "agent_name": agent_name,
            "error_code": row.get("error_code"),
            "error_summary": row.get("error_summary"),
            "correlation_id": row.get("correlation_id"),
            "agent_settled": _nullable_bool(row.get("agent_settled")),
            "task_verified": _nullable_bool(row.get("task_verified")),
            "receipt_kind": row.get("receipt_kind"),
            "execution_path": row.get("execution_path"),
            "herdr_workspace_id": herdr_workspace_id,
            "created_at": _number(row["created_at"]),
            "updated_at": _number(row["updated_at"]),
            "runtime": runtime,
            "drift": drift,
        }


def _attention(
    jobs: list[dict[str, object]],
    herdr: HerdrObservation,
    now: float,
) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    if herdr.health != "ok":
        items.append(
            {
                "severity": "critical",
                "code": "herdr_unavailable",
                "job_id": None,
                "title": "Herdr observation unavailable",
                "message": herdr.error_code or "unknown Herdr error",
            }
        )
    for job in jobs:
        state = str(job["state"])
        if state == "blocked":
            items.append(
                _job_attention(
                    job,
                    "critical",
                    "job_blocked",
                    job.get("error_code") or "Agent needs attention",
                )
            )
        elif state == "failed":
            items.append(
                _job_attention(
                    job,
                    "critical",
                    "job_failed",
                    job.get("error_code") or "Attempts exhausted",
                )
            )
        drift = job.get("drift")
        for code in drift if isinstance(drift, list) else []:
            items.append(
                _job_attention(
                    job,
                    "warning",
                    str(code),
                    str(code).replace("_", " "),
                )
            )
        updated_at = job.get("updated_at")
        lease_until = job.get("lease_until")
        if (
            state == "running"
            and isinstance(updated_at, (int, float))
            and now - updated_at > 300
            and not isinstance(lease_until, (int, float))
        ):
            items.append(
                _job_attention(
                    job,
                    "warning",
                    "job_stale",
                    "Running job has no lease and no durable state change for more than 5 minutes",
                )
            )
    return items


def _nullable_bool(value: object) -> bool | None:
    if value is None:
        return None
    return bool(value)


def _job_attention(
    job: Mapping[str, object],
    severity: str,
    code: str,
    message: object,
) -> dict[str, object]:
    return {
        "severity": severity,
        "code": code,
        "job_id": job["id"],
        "title": job["title"],
        "message": str(message),
    }


def _topology(herdr: HerdrObservation, project_label: str) -> dict[str, object]:
    agents_by_pane = _agents_by_pane(herdr.agents)
    panes_by_tab = _panes_by_tab(herdr.panes, agents_by_pane)
    tabs_by_workspace = _tabs_by_workspace(herdr.tabs, panes_by_tab)
    worktree_by_workspace = _worktrees_by_workspace(herdr.worktrees)
    workspaces, worktrees = _project_workspaces(
        herdr.workspaces,
        tabs_by_workspace,
        worktree_by_workspace,
    )
    projects = _project_topology(worktrees, project_label)
    return {"workspaces": workspaces, "projects": projects}


def _agents_by_pane(
    agents: tuple[dict[str, object], ...],
) -> dict[str, list[dict[str, object]]]:
    result: dict[str, list[dict[str, object]]] = {}
    for agent in agents:
        pane_id = agent.get("pane_id")
        if isinstance(pane_id, str):
            result.setdefault(pane_id, []).append(agent)
    return result


def _panes_by_tab(
    panes: tuple[dict[str, object], ...],
    agents_by_pane: Mapping[str, list[dict[str, object]]],
) -> dict[str, list[dict[str, object]]]:
    result: dict[str, list[dict[str, object]]] = {}
    for pane in panes:
        tab_id = pane.get("tab_id")
        if not isinstance(tab_id, str):
            continue
        candidates = agents_by_pane.get(str(pane.get("pane_id")), [])
        matching_agent = next(
            (candidate for candidate in candidates if _same_topology_location(pane, candidate)),
            None,
        )
        projected = dict(pane)
        projected["agent"] = dict(matching_agent) if matching_agent is not None else None
        result.setdefault(tab_id, []).append(projected)
    return result


def _tabs_by_workspace(
    tabs: tuple[dict[str, object], ...],
    panes_by_tab: Mapping[str, list[dict[str, object]]],
) -> dict[str, list[dict[str, object]]]:
    result: dict[str, list[dict[str, object]]] = {}
    for tab in tabs:
        workspace_id = tab.get("workspace_id")
        tab_id = tab.get("tab_id")
        if not isinstance(workspace_id, str) or not isinstance(tab_id, str):
            continue
        projected = dict(tab)
        projected["panes"] = [
            pane for pane in panes_by_tab.get(tab_id, []) if _same_topology_location(tab, pane)
        ]
        result.setdefault(workspace_id, []).append(projected)
    return result


def _worktrees_by_workspace(
    worktrees: tuple[dict[str, object], ...],
) -> dict[str, dict[str, object]]:
    return {
        str(row["open_workspace_id"]): row
        for row in worktrees
        if isinstance(row.get("open_workspace_id"), str)
    }


def _project_workspaces(
    workspaces: tuple[dict[str, object], ...],
    tabs_by_workspace: Mapping[str, list[dict[str, object]]],
    worktree_by_workspace: Mapping[str, dict[str, object]],
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    projected_workspaces: list[dict[str, object]] = []
    projected_worktrees: list[dict[str, object]] = []
    for workspace in workspaces:
        workspace_id = workspace.get("workspace_id")
        if not isinstance(workspace_id, str):
            continue
        projected = dict(workspace)
        projected["tabs"] = tabs_by_workspace.get(workspace_id, [])
        linked_worktree = worktree_by_workspace.get(workspace_id, projected.get("worktree"))
        projected["worktree"] = linked_worktree
        projected_workspaces.append(projected)
        projected_worktrees.append(_project_worktree(workspace_id, projected, linked_worktree))
    return projected_workspaces, projected_worktrees


def _project_worktree(
    workspace_id: str,
    workspace: Mapping[str, object],
    linked_worktree: object,
) -> dict[str, object]:
    linked = linked_worktree if isinstance(linked_worktree, dict) else {}
    return {
        "worktree_id": workspace_id,
        "workspace_id": workspace_id,
        "label": linked.get("label") or workspace.get("label") or workspace_id,
        "path": linked.get("path"),
        "branch": linked.get("branch"),
        "is_linked_worktree": linked.get("is_linked_worktree") is True,
        "tabs": workspace["tabs"],
    }


def _project_topology(
    worktrees: list[dict[str, object]],
    project_label: str,
) -> list[dict[str, object]]:
    if not worktrees:
        return []
    return [
        {
            "project_id": f"workflow:{project_label}",
            "label": project_label,
            "worktrees": worktrees,
        }
    ]


def _same_topology_location(
    left: Mapping[str, object],
    right: Mapping[str, object],
) -> bool:
    for field in ("workspace_id", "tab_id"):
        left_value = left.get(field)
        right_value = right.get(field)
        if (
            isinstance(left_value, str)
            and isinstance(right_value, str)
            and left_value != right_value
        ):
            return False
    return True


def _timeline(
    queue: QueueObservation,
    jobs: list[dict[str, object]],
) -> list[dict[str, object]]:
    jobs_by_id = {_integer(job["id"]): job for job in jobs}
    candidates: list[tuple[float, str, bool, Mapping[str, object], Mapping[str, object]]] = [
        (_number(job["created_at"]), f"job:{job['id']}:created", False, job, job) for job in jobs
    ]
    for receipt in queue.receipts:
        job_id = _integer(receipt["job_id"])
        matching_job = jobs_by_id.get(job_id)
        if matching_job is None:
            continue
        candidates.append(
            (
                _number(receipt["observed_at"]),
                f"receipt:{receipt['id']}",
                True,
                receipt,
                matching_job,
            )
        )
    top = heapq.nlargest(100, candidates, key=lambda item: (item[0], item[1]))
    events: list[dict[str, object]] = []
    for at, event_id, is_receipt, row, job_entry in top:
        if not is_receipt:
            events.append(
                {
                    "id": event_id,
                    "type": "enqueued",
                    "at": row["created_at"],
                    "job_id": row["id"],
                    "title": row["title"],
                    "state": "pending",
                    "attempt": 0,
                    "agent_state": None,
                    "error_code": None,
                    "detail": f"{row['harness']} · {row.get('placement') or 'auto'}",
                }
            )
        else:
            events.append(
                {
                    "id": event_id,
                    "type": "receipt",
                    "at": at,
                    "job_id": job_entry["id"],
                    "title": job_entry["title"],
                    "state": row["state"],
                    "attempt": _integer(row["attempt"]),
                    "agent_state": row["agent_state"],
                    "error_code": row["error_code"],
                    "correlation_id": row.get("correlation_id"),
                    "detail": (
                        f"{row['agent_name']} · "
                        f"{row.get('placement') or job_entry.get('placement') or 'tab'}"
                    ),
                }
            )
    return events


def _integer(value: object) -> int:
    if type(value) is int:
        return value
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("dashboard_integer_invalid")
    return int(value)


def _number(value: object) -> float:
    if type(value) is float:
        return value
    if type(value) is int:
        return float(value)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("dashboard_number_invalid")
    return float(value)
