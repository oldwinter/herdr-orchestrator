"""Workspace-scoped queue read and indexing helpers."""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from herdr_orchestrator.attempts import AttemptLedger, StoreError
from herdr_orchestrator.model import ClaimedJob, Harness, JobState, PlacementTarget


@dataclass(slots=True)
class _SlotOccupancy:
    active_counts: Counter[str]
    reserved_counts: Counter[str]
    owners: dict[str, set[int]]


def _candidate_slot_names(
    row: sqlite3.Row,
    harness_value: str,
    placement_value: str,
    slot_names: Mapping[str, Sequence[str]] | None,
) -> tuple[str, ...]:
    slot_key = (
        f"{harness_value}:{placement_value}:{row['id']}"
        if placement_value == PlacementTarget.WORKTREE.value
        else f"{harness_value}:{placement_value}"
    )
    names = tuple(
        (slot_names.get(slot_key) or slot_names.get(harness_value) or ()) if slot_names else ()
    )
    return names or (f"ho-{harness_value}",)


def _busy_slots(
    connection: sqlite3.Connection,
    workflow: str,
    now: float,
    *,
    workspace: str | None = None,
    include_legacy: bool = False,
) -> _SlotOccupancy:
    query = """
        SELECT jobs.id, jobs.harness, jobs.agent_name, jobs.lease_until FROM jobs AS jobs
        WHERE jobs.workflow = ? AND jobs.state IN (?, ?)
    """
    parameters: tuple[object, ...] = (workflow, JobState.RUNNING.value, JobState.BLOCKED.value)
    scope, scope_parameters = resolved_workspace_clause(
        connection,
        workflow,
        workspace,
        include_legacy=include_legacy,
    )
    query += scope
    parameters += scope_parameters
    rows = connection.execute(query, parameters).fetchall()
    slots = _SlotOccupancy(Counter(), Counter(), {})
    for row in rows:
        harness_value = str(row["harness"])
        slots.reserved_counts[harness_value] += 1
        if row["lease_until"] is not None and row["lease_until"] > now:
            slots.active_counts[harness_value] += 1
        agent_name = row["agent_name"]
        if isinstance(agent_name, str) and agent_name:
            slots.owners.setdefault(agent_name, set()).add(int(row["id"]))
    return slots


def _fresh_health(
    connection: sqlite3.Connection,
    *,
    workflow: str,
    workspace: str,
    harness: str,
    now: float,
) -> bool:
    row = connection.execute(
        """
        SELECT status, expires_at, cooldown_until
        FROM harness_health
        WHERE workflow = ? AND workspace = ? AND harness = ?
        """,
        (workflow, workspace, harness),
    ).fetchone()
    if row is None or row["status"] != "ready":
        return False
    expires_at = row["expires_at"]
    cooldown_until = row["cooldown_until"]
    return (
        isinstance(expires_at, (int, float))
        and expires_at > now
        and (
            cooldown_until is None
            or (isinstance(cooldown_until, (int, float)) and cooldown_until <= now)
        )
    )


def _harness_passes_validators(
    connection: sqlite3.Connection,
    *,
    workflow: str,
    harness_value: str,
    now: float,
    health_workspace: str | None,
    static_validator: Callable[[str], bool] | None,
    static_cache: dict[str, bool],
    health_cache: dict[str, bool],
) -> bool:
    if static_validator is not None:
        valid = static_cache.get(harness_value)
        if valid is None:
            try:
                valid = bool(static_validator(harness_value))
            except Exception:
                valid = False
            static_cache[harness_value] = valid
        if not valid:
            return False
    if health_workspace is not None:
        healthy = health_cache.get(harness_value)
        if healthy is None:
            healthy = _fresh_health(
                connection,
                workflow=workflow,
                workspace=health_workspace,
                harness=harness_value,
                now=now,
            )
            health_cache[harness_value] = healthy
        if not healthy:
            return False
    return True


def _claim_candidate(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    now: float,
    lease_until: float,
    allowed_values: set[str] | None,
    slot_names: Mapping[str, Sequence[str]] | None,
    slot_limits: Mapping[str, int] | None,
    slots: _SlotOccupancy,
    health_workspace: str | None,
    static_validator: Callable[[str], bool] | None,
    static_cache: dict[str, bool],
    health_cache: dict[str, bool],
) -> ClaimedJob | None:
    harness_value = str(row["harness"])
    placement_value = str(row["placement"])
    if allowed_values is not None and harness_value not in allowed_values:
        return None
    if not _harness_passes_validators(
        connection,
        workflow=str(row["workflow"]),
        harness_value=harness_value,
        now=now,
        health_workspace=health_workspace,
        static_validator=static_validator,
        static_cache=static_cache,
        health_cache=health_cache,
    ):
        return None
    names = _candidate_slot_names(row, harness_value, placement_value, slot_names)
    limit = slot_limits.get(harness_value, len(names)) if slot_limits is not None else len(names)
    if slots.active_counts[harness_value] >= limit:
        return None
    if row["state"] == JobState.RUNNING.value:
        persisted_name = row["agent_name"]
        if not isinstance(persisted_name, str) or not persisted_name:
            raise StoreError("attempt_agent_missing")
        if slots.owners.get(persisted_name) != {int(row["id"])}:
            return None
        recovered = AttemptLedger.reclaim(
            connection,
            row,
            now=now,
            lease_until=lease_until,
        )
        slots.active_counts[harness_value] += 1
        return recovered
    if slots.reserved_counts[harness_value] >= limit:
        return None
    agent_name = next((name for name in names if name not in slots.owners), None)
    if agent_name is None:
        return None
    claimed = AttemptLedger.create_claim(
        connection,
        row,
        agent_name=agent_name,
        now=now,
        lease_until=lease_until,
    )
    slots.active_counts[harness_value] += 1
    slots.reserved_counts[harness_value] += 1
    slots.owners.setdefault(agent_name, set()).add(claimed.job_id)
    return claimed


def _harness_saturated(
    harness_value: str,
    slots: _SlotOccupancy,
    slot_limits: Mapping[str, int] | None,
) -> bool:
    if slot_limits is None or harness_value not in slot_limits:
        return False
    cap = slot_limits[harness_value]
    return slots.reserved_counts[harness_value] >= cap or slots.active_counts[harness_value] >= cap


def claim_jobs(
    connection: sqlite3.Connection,
    workflow: str,
    *,
    now: float,
    lease_until: float,
    limit: int,
    allowed_values: set[str] | None,
    slot_names: Mapping[str, Sequence[str]] | None,
    slot_limits: Mapping[str, int] | None,
    workspace: str | None,
    include_legacy: bool,
    health_workspace: str | None,
    static_validator: Callable[[str], bool] | None,
    allowed_job_ids: set[int] | None,
) -> list[ClaimedJob]:
    claimed: list[ClaimedJob] = []
    static_cache: dict[str, bool] = {}
    health_cache: dict[str, bool] = {}
    slots = _busy_slots(
        connection,
        workflow,
        now,
        workspace=workspace,
        include_legacy=include_legacy,
    )
    for row in expired_running_candidates(
        connection,
        workflow,
        now,
        workspace=workspace,
        include_legacy=include_legacy,
        allowed_values=allowed_values,
    ):
        job = _claim_candidate(
            connection,
            row,
            now=now,
            lease_until=lease_until,
            allowed_values=allowed_values,
            slot_names=slot_names,
            slot_limits=slot_limits,
            slots=slots,
            health_workspace=health_workspace,
            static_validator=static_validator,
            static_cache=static_cache,
            health_cache=health_cache,
        )
        if job is not None:
            claimed.append(job)
            if len(claimed) >= limit:
                return claimed
    batch_size = max(limit * 4, 32)
    cursor: tuple[float, int] | None = None
    excluded: set[str] = {
        harness
        for harness in (slot_limits or ())
        if _harness_saturated(harness, slots, slot_limits)
    }
    while len(claimed) < limit:
        rows = pending_candidates_batch(
            connection,
            workflow,
            now,
            batch_size=batch_size,
            cursor=cursor,
            workspace=workspace,
            include_legacy=include_legacy,
            allowed_values=allowed_values,
            excluded_harnesses=excluded or None,
        )
        if not rows:
            break
        cursor = (float(rows[-1]["created_at"]), int(rows[-1]["id"]))
        for row in rows:
            if allowed_job_ids is not None and int(row["id"]) not in allowed_job_ids:
                continue
            harness_value = str(row["harness"])
            job = _claim_candidate(
                connection,
                row,
                now=now,
                lease_until=lease_until,
                allowed_values=allowed_values,
                slot_names=slot_names,
                slot_limits=slot_limits,
                slots=slots,
                health_workspace=health_workspace,
                static_validator=static_validator,
                static_cache=static_cache,
                health_cache=health_cache,
            )
            if job is None:
                if (
                    static_cache.get(harness_value) is False
                    or health_cache.get(harness_value) is False
                    or _harness_saturated(harness_value, slots, slot_limits)
                ):
                    excluded.add(harness_value)
                continue
            claimed.append(job)
            if len(claimed) >= limit:
                return claimed
            if _harness_saturated(harness_value, slots, slot_limits):
                excluded.add(harness_value)
        if len(rows) < batch_size:
            break
    return claimed


_REQUIRED_TABLES = frozenset(
    {
        "schema_meta",
        "jobs",
        "receipts",
        "metadata",
        "harness_health",
        "job_attempts",
        "job_dependencies",
        "supervision_messages",
        "supervision_gates",
        "supervision_broadcasts",
    }
)
_REQUIRED_INDEXES = frozenset(
    {
        "jobs_runnable",
        "jobs_workflow_state_created",
        "jobs_workflow_workspace_state",
        "jobs_workflow_placement",
        "receipts_stale_observed",
        "receipts_job_stale",
        "receipts_created_panes",
        "harness_health_scope",
        "job_attempts_active",
        "supervision_inbox",
        "supervision_replies",
        "supervision_gates_job_status",
    }
)
_WORKSPACE_CLAUSE = """ AND (
            {alias}.workspace = ?
            OR (
                {alias}.workspace IS NULL
                AND NOT EXISTS (
                    SELECT 1 FROM jobs AS scoped_jobs
                    WHERE scoped_jobs.workflow = {alias}.workflow
                      AND scoped_jobs.workspace IS NOT NULL
                )
            )
        )
        """


def schema_is_current(connection: sqlite3.Connection, schema_version: int) -> bool:
    objects = {
        (str(row[0]), str(row[1]))
        for row in connection.execute(
            "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'index')"
        )
    }
    tables = {name for kind, name in objects if kind == "table"}
    indexes = {name for kind, name in objects if kind == "index"}
    if not (tables >= _REQUIRED_TABLES and indexes >= _REQUIRED_INDEXES):
        return False
    row = connection.execute("SELECT version FROM schema_meta LIMIT 1").fetchone()
    return row is not None and int(row["version"]) == schema_version


def ensure_query_indexes(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE INDEX IF NOT EXISTS jobs_workflow_state_created
            ON jobs(workflow, state, created_at, id)
        """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS jobs_workflow_workspace_state
            ON jobs(workflow, workspace, state, harness)
        """)
    job_columns = {
        str(row["name"]) for row in connection.execute("PRAGMA table_info(jobs)").fetchall()
    }
    if "placement" in job_columns:
        connection.execute("""
            CREATE INDEX IF NOT EXISTS jobs_workflow_placement
                ON jobs(workflow, placement)
            """)
    receipt_columns = {
        str(row["name"]) for row in connection.execute("PRAGMA table_info(receipts)").fetchall()
    }
    if "is_stale" in receipt_columns:
        connection.execute("""
            CREATE INDEX IF NOT EXISTS receipts_stale_observed
                ON receipts(is_stale, observed_at, id)
            """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS receipts_job_stale
                ON receipts(job_id, is_stale)
            """)
        if {"member_reused", "pane_id"}.issubset(receipt_columns):
            connection.execute("""
                CREATE INDEX IF NOT EXISTS receipts_created_panes
                    ON receipts(is_stale, member_reused, observed_at, id)
                """)


def workspace_matches(
    value: object,
    workspace: str,
    *,
    include_legacy: bool,
    has_scoped_jobs: bool,
) -> bool:
    return value == workspace or include_legacy and value is None and not has_scoped_jobs


def workspace_clause(
    workspace: str | Path | None,
    *,
    include_legacy: bool,
    alias: str = "jobs",
) -> tuple[str, tuple[object, ...]]:
    if workspace is None:
        return "", ()
    target = str(workspace)
    if not include_legacy:
        return f" AND {alias}.workspace = ?", (target,)
    # The alias is a local SQL identifier and all values are bound.
    return (
        _WORKSPACE_CLAUSE.format(alias=alias),  # nosec B608
        (target,),
    )


def resolved_workspace_clause(
    connection: sqlite3.Connection,
    workflow: str,
    workspace: str | Path | None,
    *,
    include_legacy: bool,
    alias: str = "jobs",
) -> tuple[str, tuple[object, ...]]:
    if workspace is None:
        return "", ()
    target = str(workspace)
    if not include_legacy:
        return f" AND {alias}.workspace = ?", (target,)
    has_scoped = (
        connection.execute(
            "SELECT 1 FROM jobs WHERE workflow = ? AND workspace IS NOT NULL LIMIT 1",
            (workflow,),
        ).fetchone()
        is not None
    )
    if has_scoped:
        return f" AND {alias}.workspace = ?", (target,)
    return f" AND ({alias}.workspace = ? OR {alias}.workspace IS NULL)", (target,)


def job_dependencies_map(
    connection: sqlite3.Connection,
    workflow: str,
    *,
    workspace: str | Path | None = None,
    include_legacy: bool = False,
) -> dict[int, tuple[int, ...]]:
    query = """
        SELECT d.job_id, d.prerequisite_id
        FROM job_dependencies AS d
        JOIN jobs AS jobs ON jobs.id = d.job_id
        WHERE jobs.workflow = ?
    """
    parameters: tuple[object, ...] = (workflow,)
    scope, scope_parameters = resolved_workspace_clause(
        connection,
        workflow,
        workspace,
        include_legacy=include_legacy,
    )
    query += scope
    parameters += scope_parameters
    query += " ORDER BY d.job_id, d.prerequisite_id"
    grouped: dict[int, list[int]] = {}
    for row in connection.execute(query, parameters):
        grouped.setdefault(int(row[0]), []).append(int(row[1]))
    return {job_id: tuple(prereqs) for job_id, prereqs in grouped.items()}


def status_counts(
    store: Any,
    workflow: str,
    *,
    allowed_harnesses: Iterable[Harness] | None = None,
    workspace: str | Path | None = None,
    include_legacy: bool = False,
) -> dict[str, int]:
    counts = {state.value: 0 for state in JobState}
    allowed_values = (
        None
        if allowed_harnesses is None
        else tuple(sorted({harness.value for harness in allowed_harnesses}))
    )
    if allowed_values is not None and not allowed_values:
        return counts
    query = "SELECT jobs.state, COUNT(*) AS count FROM jobs AS jobs WHERE jobs.workflow = ?"
    parameters: list[object] = [workflow]
    if allowed_values is not None:
        placeholders = ", ".join("?" for _ in allowed_values)
        query += f" AND jobs.harness IN ({placeholders})"
        parameters.extend(allowed_values)
    with store._connect() as connection:
        scope, scope_parameters = resolved_workspace_clause(
            connection,
            workflow,
            workspace,
            include_legacy=include_legacy,
        )
        query += scope + " GROUP BY jobs.state"
        parameters.extend(scope_parameters)
        for row in connection.execute(query, parameters):
            counts[str(row["state"])] = int(row["count"])
    return counts


def expired_running_candidates(
    connection: sqlite3.Connection,
    workflow: str,
    now: float,
    *,
    workspace: str | None = None,
    include_legacy: bool = False,
    allowed_values: set[str] | None = None,
) -> list[sqlite3.Row]:
    query = """
        SELECT jobs.* FROM jobs AS jobs
        WHERE jobs.workflow = ?
          AND jobs.state = ?
          AND jobs.placement IS NOT NULL
          AND jobs.lease_until <= ?
    """
    parameters: list[object] = [workflow, JobState.RUNNING.value, now]
    if allowed_values is not None:
        if not allowed_values:
            return []
        ordered = sorted(allowed_values)
        query += f" AND jobs.harness IN ({', '.join('?' for _ in ordered)})"
        parameters.extend(ordered)
    scope, scope_parameters = resolved_workspace_clause(
        connection,
        workflow,
        workspace,
        include_legacy=include_legacy,
    )
    query += scope
    parameters.extend(scope_parameters)
    query += " ORDER BY jobs.created_at, jobs.id"
    return connection.execute(query, parameters).fetchall()


def pending_candidates_batch(
    connection: sqlite3.Connection,
    workflow: str,
    now: float,
    *,
    batch_size: int,
    cursor: tuple[float, int] | None = None,
    workspace: str | None = None,
    include_legacy: bool = False,
    allowed_values: set[str] | None = None,
    excluded_harnesses: set[str] | None = None,
) -> list[sqlite3.Row]:
    query = """
        SELECT jobs.* FROM jobs AS jobs
        WHERE jobs.workflow = ?
          AND jobs.state = ?
          AND jobs.placement IS NOT NULL
          AND jobs.available_at <= ?
          AND jobs.attempts < jobs.max_attempts
          AND NOT EXISTS (
              SELECT 1 FROM job_dependencies d JOIN jobs p ON p.id = d.prerequisite_id
              WHERE d.job_id = jobs.id
                AND (p.state != 'succeeded' OR p.task_verified IS NOT 1)
          )
          AND NOT EXISTS (
              SELECT 1 FROM supervision_gates g
              WHERE g.job_id = jobs.id AND g.status != 'resolved'
          )
    """
    parameters: list[object] = [workflow, JobState.PENDING.value, now]
    if allowed_values is not None:
        if not allowed_values:
            return []
        ordered = sorted(allowed_values)
        query += f" AND jobs.harness IN ({', '.join('?' for _ in ordered)})"
        parameters.extend(ordered)
    if excluded_harnesses:
        excluded = sorted(excluded_harnesses)
        query += f" AND jobs.harness NOT IN ({', '.join('?' for _ in excluded)})"
        parameters.extend(excluded)
    if cursor is not None:
        query += " AND (jobs.created_at > ? OR (jobs.created_at = ? AND jobs.id > ?))"
        parameters.extend((cursor[0], cursor[0], cursor[1]))
    scope, scope_parameters = resolved_workspace_clause(
        connection,
        workflow,
        workspace,
        include_legacy=include_legacy,
    )
    query += scope
    parameters.extend(scope_parameters)
    query += " ORDER BY jobs.created_at, jobs.id LIMIT ?"
    parameters.append(batch_size)
    return connection.execute(query, parameters).fetchall()


def worktree_job_harnesses(
    store: Any,
    workflow: str,
    *,
    workspace: str | Path | None = None,
    include_legacy: bool = False,
) -> list[tuple[int, Harness]]:
    query = """
        SELECT jobs.id, jobs.harness
        FROM jobs AS jobs
        WHERE jobs.workflow = ? AND jobs.placement = ?
    """
    parameters: list[object] = [workflow, PlacementTarget.WORKTREE.value]
    with store._connect() as connection:
        scope, scope_parameters = resolved_workspace_clause(
            connection,
            workflow,
            workspace,
            include_legacy=include_legacy,
        )
        rows = connection.execute(query + scope, (*parameters, *scope_parameters)).fetchall()
    return [(int(row["id"]), Harness(str(row["harness"]))) for row in rows]


def pending_jobs_for_harnesses(
    store: Any,
    workflow: str,
    harnesses: Iterable[Harness],
    *,
    workspace: str | Path | None = None,
    include_legacy: bool = False,
) -> list[tuple[int, Harness]]:
    values = tuple(sorted({harness.value for harness in harnesses}))
    if not values:
        return []
    placeholders = ", ".join("?" for _ in values)
    query = (
        "SELECT jobs.id, jobs.harness "
        "FROM jobs AS jobs "
        "WHERE jobs.workflow = ? AND jobs.state = ?"
    )
    query += f" AND jobs.harness IN ({placeholders})"
    parameters: list[object] = [workflow, JobState.PENDING.value, *values]
    with store._connect() as connection:
        scope, scope_parameters = resolved_workspace_clause(
            connection,
            workflow,
            workspace,
            include_legacy=include_legacy,
        )
        rows = connection.execute(
            query + scope + " ORDER BY jobs.id", (*parameters, *scope_parameters)
        ).fetchall()
    return [(int(row["id"]), Harness(str(row["harness"]))) for row in rows]


def pending_placed_jobs(
    store: Any,
    workflow: str,
    *,
    workspace: str | Path | None = None,
    include_legacy: bool = False,
) -> list[dict[str, object]]:
    query = """
        SELECT jobs.id, jobs.state, jobs.placement, jobs.title, jobs.dedupe_key
        FROM jobs AS jobs
        WHERE jobs.workflow = ? AND jobs.state = ? AND jobs.placement IS NOT NULL
    """
    parameters: list[object] = [workflow, JobState.PENDING.value]
    with store._connect() as connection:
        scope, scope_parameters = resolved_workspace_clause(
            connection,
            workflow,
            workspace,
            include_legacy=include_legacy,
        )
        rows = connection.execute(
            query + scope + " ORDER BY jobs.id", (*parameters, *scope_parameters)
        ).fetchall()
    return [dict(row) for row in rows]


def created_agent_panes(
    store: Any,
    workflow: str,
    *,
    workspace: str | Path | None = None,
    include_legacy: bool = False,
) -> dict[str, str]:
    query = """
        SELECT receipts.agent_name, receipts.pane_id
        FROM receipts
        JOIN jobs ON jobs.id = receipts.job_id
        WHERE jobs.workflow = ?
          AND receipts.member_reused = 0
          AND receipts.is_stale = 0
          AND receipts.pane_id IS NOT NULL
          AND receipts.placement IN (?, ?)
    """
    parameters: list[object] = [
        workflow,
        PlacementTarget.TAB.value,
        PlacementTarget.PANE.value,
    ]
    with store._connect() as connection:
        scope, scope_parameters = resolved_workspace_clause(
            connection,
            workflow,
            workspace,
            include_legacy=include_legacy,
        )
        rows = connection.execute(
            query + scope + " ORDER BY receipts.observed_at, receipts.id",
            (*parameters, *scope_parameters),
        ).fetchall()
    return {str(row["agent_name"]): str(row["pane_id"]) for row in rows}


def unplaced_jobs(
    store: Any,
    workflow: str,
    *,
    allowed_harnesses: Iterable[Harness] | None = None,
    workspace: str | Path | None = None,
    include_legacy: bool = False,
) -> list[dict[str, object]]:
    allowed_values = (
        None if allowed_harnesses is None else {harness.value for harness in allowed_harnesses}
    )
    query = """
        SELECT id, title, harness, prompt, dedupe_key
        FROM jobs AS jobs
        WHERE jobs.workflow = ? AND jobs.state = ? AND jobs.placement IS NULL
    """
    parameters: tuple[object, ...] = (workflow, JobState.PENDING.value)
    with store._connect() as connection:
        scope, scope_parameters = resolved_workspace_clause(
            connection,
            workflow,
            workspace,
            include_legacy=include_legacy,
        )
        rows = connection.execute(
            query + scope + " ORDER BY created_at, id",
            (*parameters, *scope_parameters),
        ).fetchall()
    return [
        dict(row) for row in rows if allowed_values is None or str(row["harness"]) in allowed_values
    ]
