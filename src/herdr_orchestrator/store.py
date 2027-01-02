from __future__ import annotations

import math
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from herdr_orchestrator.attempts import AttemptLedger, StoreError
from herdr_orchestrator.attempts_legacy import (
    migrate_v4_to_v5 as _migrate_attempts_v4_to_v5,
)
from herdr_orchestrator.completion import CompletionPolicy, VerificationClass
from herdr_orchestrator.model import (
    AttemptPhase,
    AttemptProgress,
    ClaimedJob,
    DispatchOutcome,
    Harness,
    JobState,
    NewJob,
    PlacementTarget,
    TaskReceipt,
)
from herdr_orchestrator.store_health import (
    HEALTH_TABLE_COLUMNS as _HEALTH_TABLE_COLUMNS,
)
from herdr_orchestrator.store_health import (
    health_row_accepts_write as _health_row_accepts_write,
)
from herdr_orchestrator.store_health import (
    health_update_statement as _health_update_statement,
)
from herdr_orchestrator.store_health import (
    migrate_legacy_health_table as _migrate_legacy_health_table,
)
from herdr_orchestrator.store_health import (
    normalize_health_write_fence as _normalize_health_write_fence,
)
from herdr_orchestrator.store_metadata import (
    metadata_float as _metadata_float,
)
from herdr_orchestrator.store_metadata import (
    reserve_planner_run as _reserve_planner_run,
)
from herdr_orchestrator.store_metadata import (
    set_metadata_float as _set_metadata_float,
)
from herdr_orchestrator.store_workspace import (
    created_agent_panes as _created_agent_panes,
)
from herdr_orchestrator.store_workspace import (
    unplaced_jobs as _unplaced_jobs,
)
from herdr_orchestrator.store_workspace import (
    workspace_clause as _workspace_clause,
)
from herdr_orchestrator.store_workspace import (
    workspace_matches as _workspace_matches,
)
from herdr_orchestrator.supervision import add_dependencies, create_schema, dependencies

SCHEMA_VERSION = 10
__all__ = ["HarnessProbeLease", "SCHEMA_VERSION", "Store", "StoreError"]

_INITIALIZE_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True)
class HarnessProbeLease:
    """Fencing identity reserved for one in-flight readiness probe."""

    revision: int
    owner: str
    lease_until: float


@dataclass(slots=True)
class _SlotOccupancy:
    active_counts: Counter[str]
    reserved_counts: Counter[str]
    owners: dict[str, set[int]]


def _nullable_bool(value: object) -> bool | None:
    if value is None:
        return None
    return bool(value)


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


def _job_contract_matches(row: sqlite3.Row, job: NewJob) -> bool:
    completion_policy = _completion_policy(job.receipt, job.completion_policy)
    return all(
        (
            row["title"] == job.title,
            row["workspace"] == job.workspace,
            row["harness"] == job.harness.value,
            row["prompt"] == job.prompt,
            row["placement"] == (job.placement.value if job.placement is not None else None),
            row["receipt_kind"] == (job.receipt.kind.value if job.receipt is not None else None),
            row["receipt_value"] == (job.receipt.value if job.receipt is not None else None),
            row["completion_policy"] == completion_policy.value,
        )
    )


def _partial_job_contract_matches(
    row: sqlite3.Row,
    *,
    title: str,
    prompt: str,
    harness: Harness | None,
    placement: PlacementTarget | None,
    receipt: TaskReceipt | None,
    completion_policy: CompletionPolicy | None,
    workspace: str | None,
) -> bool:
    effective_policy = _completion_policy(receipt, completion_policy)
    return all(
        (
            row["title"] == title,
            row["workspace"] == workspace,
            row["prompt"] == prompt,
            harness is None or row["harness"] == harness.value,
            placement is None or row["placement"] == placement.value,
            row["receipt_kind"] == (receipt.kind.value if receipt is not None else None),
            row["receipt_value"] == (receipt.value if receipt is not None else None),
            row["completion_policy"] == effective_policy.value,
        )
    )


def _completion_policy(
    receipt: TaskReceipt | None,
    requested: CompletionPolicy | None,
) -> CompletionPolicy:
    if requested is None:
        return (
            CompletionPolicy.RECEIPT_V1
            if receipt is not None
            else CompletionPolicy.LEGACY_UNVERIFIED
        )
    if requested is CompletionPolicy.STRUCTURED_V2 and receipt is None:
        return requested
    if requested is CompletionPolicy.RECEIPT_V1 and receipt is not None:
        return requested
    if requested is CompletionPolicy.LEGACY_UNVERIFIED and receipt is None:
        return requested
    raise StoreError("completion_policy_invalid")


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path

    def initialize(self) -> None:
        with _INITIALIZE_LOCK:
            self._initialize()

    def _initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(f"""
                CREATE TABLE IF NOT EXISTS schema_meta (
                    version INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workflow TEXT NOT NULL,
                    workspace TEXT,
                    title TEXT NOT NULL,
                    harness TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    dedupe_key TEXT NOT NULL,
                    placement TEXT,
                    state TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL,
                    available_at REAL NOT NULL,
                    lease_until REAL,
                    agent_name TEXT,
                    error_code TEXT,
                    execution_path TEXT,
                    herdr_workspace_id TEXT,
                    receipt_kind TEXT,
                    receipt_value TEXT,
                    completion_policy TEXT NOT NULL DEFAULT 'legacy-unverified',
                    verification_class TEXT NOT NULL DEFAULT 'unverified',
                    completion_status TEXT,
                    completion_evidence_summary TEXT,
                    completion_error_code TEXT,
                    agent_settled INTEGER,
                    task_verified INTEGER,
                    error_summary TEXT,
                    correlation_id TEXT,
                    current_attempt_id INTEGER,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(workflow, dedupe_key)
                );
                CREATE INDEX IF NOT EXISTS jobs_runnable
                    ON jobs(workflow, state, available_at, lease_until);
                CREATE TABLE IF NOT EXISTS receipts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER NOT NULL REFERENCES jobs(id),
                    attempt INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    agent_state TEXT NOT NULL,
                    member_reused INTEGER NOT NULL,
                    pane_id TEXT,
                    error_code TEXT,
                    placement TEXT,
                    execution_path TEXT,
                    herdr_workspace_id TEXT,
                    agent_settled INTEGER,
                    task_verified INTEGER,
                    completion_policy TEXT NOT NULL DEFAULT 'legacy-unverified',
                    verification_class TEXT NOT NULL DEFAULT 'unverified',
                    completion_status TEXT,
                    completion_evidence_summary TEXT,
                    completion_error_code TEXT,
                    error_summary TEXT,
                    correlation_id TEXT,
                    attempt_id INTEGER,
                    fencing_token TEXT,
                    operation_token TEXT,
                    operation_sequence INTEGER,
                    event_kind TEXT,
                    is_stale INTEGER NOT NULL DEFAULT 0,
                    observed_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS harness_health (
                    {_HEALTH_TABLE_COLUMNS}
                );
                CREATE INDEX IF NOT EXISTS harness_health_scope
                    ON harness_health(workflow, workspace, harness);
                """)
            AttemptLedger.create_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT version FROM schema_meta LIMIT 1").fetchone()
            if row is None:
                connection.execute("INSERT INTO schema_meta(version) VALUES (?)", (SCHEMA_VERSION,))
            else:
                version = int(row["version"])
                if version == 1:
                    self._migrate_v1_to_v2(connection)
                    version = 2
                if version == 2:
                    self._migrate_v2_to_v3(connection)
                    version = 3
                if version == 3:
                    self._migrate_v3_to_v4(connection)
                    version = 4
                if version == 4:
                    self._migrate_v4_to_v5(connection)
                    version = 5
                if version == 5:
                    self._migrate_v5_to_v6(connection)
                    version = 6
                if version == 6:
                    self._migrate_v6_to_v7(connection)
                    version = 7
                if version == 7:
                    self._migrate_v7_to_v8(connection)
                    version = 8
                if version == 8:
                    self._ensure_v8_columns(connection)
                    _migrate_legacy_health_table(connection)
                    connection.execute("UPDATE schema_meta SET version = 9")
                    version = 9
                if version == 9:
                    create_schema(connection)
                    connection.execute("UPDATE schema_meta SET version = 10")
                    version = 10
                if version != SCHEMA_VERSION:
                    raise StoreError(f"unsupported_schema_version: {version}")
            create_schema(connection)

    def _migrate_v1_to_v2(self, connection: sqlite3.Connection) -> None:
        self._add_column_if_missing(connection, "jobs", "placement", "TEXT")
        connection.execute(
            "UPDATE jobs SET placement = ? WHERE placement IS NULL",
            (PlacementTarget.TAB.value,),
        )
        self._add_column_if_missing(connection, "jobs", "execution_path", "TEXT")
        self._add_column_if_missing(connection, "jobs", "herdr_workspace_id", "TEXT")
        self._add_column_if_missing(connection, "receipts", "placement", "TEXT")
        connection.execute(
            "UPDATE receipts SET placement = ? WHERE placement IS NULL",
            (PlacementTarget.TAB.value,),
        )
        self._add_column_if_missing(connection, "receipts", "execution_path", "TEXT")
        self._add_column_if_missing(connection, "receipts", "herdr_workspace_id", "TEXT")
        connection.execute("UPDATE schema_meta SET version = 2")

    def _migrate_v2_to_v3(self, connection: sqlite3.Connection) -> None:
        self._add_column_if_missing(connection, "jobs", "receipt_kind", "TEXT")
        self._add_column_if_missing(connection, "jobs", "receipt_value", "TEXT")
        self._add_column_if_missing(connection, "jobs", "agent_settled", "INTEGER")
        self._add_column_if_missing(connection, "jobs", "task_verified", "INTEGER")
        self._add_column_if_missing(connection, "jobs", "error_summary", "TEXT")
        self._add_column_if_missing(connection, "receipts", "agent_settled", "INTEGER")
        self._add_column_if_missing(connection, "receipts", "task_verified", "INTEGER")
        self._add_column_if_missing(connection, "receipts", "error_summary", "TEXT")
        connection.execute("UPDATE schema_meta SET version = 3")

    def _migrate_v3_to_v4(self, connection: sqlite3.Connection) -> None:
        self._add_column_if_missing(connection, "jobs", "correlation_id", "TEXT")
        self._add_column_if_missing(connection, "receipts", "correlation_id", "TEXT")
        connection.execute("UPDATE schema_meta SET version = 4")

    def _migrate_v4_to_v5(self, connection: sqlite3.Connection) -> None:
        _migrate_attempts_v4_to_v5(connection, self._add_column_if_missing)

    def _migrate_v5_to_v6(self, connection: sqlite3.Connection) -> None:
        for table in ("jobs", "job_attempts", "receipts"):
            self._add_column_if_missing(connection, table, "completion_policy", "TEXT")
            self._add_column_if_missing(connection, table, "verification_class", "TEXT")
            self._add_column_if_missing(connection, table, "completion_status", "TEXT")
            self._add_column_if_missing(
                connection,
                table,
                "completion_evidence_summary",
                "TEXT",
            )
            self._add_column_if_missing(connection, table, "completion_error_code", "TEXT")
        connection.execute(
            """
            UPDATE jobs
            SET completion_policy = CASE
                    WHEN receipt_kind IS NULL THEN ? ELSE ? END,
                verification_class = CASE
                    WHEN receipt_kind IS NULL THEN ?
                    WHEN task_verified = 1 THEN ?
                    WHEN task_verified = 0 THEN ?
                    ELSE ? END,
                completion_status = CASE
                    WHEN receipt_kind IS NOT NULL AND task_verified = 1 THEN ?
                    ELSE NULL END,
                completion_error_code = CASE
                    WHEN receipt_kind IS NOT NULL AND task_verified = 0
                    THEN COALESCE(error_code, 'completion_verification_failed')
                    ELSE NULL END
            """,
            (
                CompletionPolicy.LEGACY_UNVERIFIED.value,
                CompletionPolicy.RECEIPT_V1.value,
                VerificationClass.UNVERIFIED.value,
                VerificationClass.VERIFIED.value,
                VerificationClass.VERIFICATION_FAILED.value,
                VerificationClass.UNVERIFIED.value,
                "completed",
            ),
        )
        evidence_values = (
            CompletionPolicy.LEGACY_UNVERIFIED.value,
            VerificationClass.UNVERIFIED.value,
            VerificationClass.VERIFIED.value,
            VerificationClass.VERIFICATION_FAILED.value,
            VerificationClass.UNVERIFIED.value,
            "completed",
        )
        connection.execute(
            """
            UPDATE job_attempts
            SET completion_policy = (
                    SELECT jobs.completion_policy
                    FROM jobs WHERE jobs.id = job_attempts.job_id
                ),
                verification_class = CASE
                    WHEN (
                        SELECT jobs.completion_policy
                        FROM jobs WHERE jobs.id = job_attempts.job_id
                    ) = ? THEN ?
                    WHEN task_verified = 1 THEN ?
                    WHEN task_verified = 0 THEN ?
                    ELSE ? END,
                completion_status = CASE
                    WHEN task_verified = 1 THEN ? ELSE NULL END,
                completion_error_code = CASE
                    WHEN task_verified = 0
                    THEN COALESCE(error_code, 'completion_verification_failed')
                    ELSE NULL END
            """,
            evidence_values,
        )
        connection.execute(
            """
            UPDATE receipts
            SET completion_policy = (
                    SELECT jobs.completion_policy FROM jobs WHERE jobs.id = receipts.job_id
                ),
                verification_class = CASE
                    WHEN (
                        SELECT jobs.completion_policy FROM jobs WHERE jobs.id = receipts.job_id
                    ) = ? THEN ?
                    WHEN task_verified = 1 THEN ?
                    WHEN task_verified = 0 THEN ?
                    ELSE ? END,
                completion_status = CASE
                    WHEN task_verified = 1 THEN ? ELSE NULL END,
                completion_error_code = CASE
                    WHEN task_verified = 0
                    THEN COALESCE(error_code, 'completion_verification_failed')
                    ELSE NULL END
            """,
            evidence_values,
        )
        connection.execute("UPDATE schema_meta SET version = 6")

    def _migrate_v6_to_v7(self, connection: sqlite3.Connection) -> None:
        self._add_column_if_missing(connection, "jobs", "workspace", "TEXT")
        connection.execute(f"""
            CREATE TABLE IF NOT EXISTS harness_health (
                {_HEALTH_TABLE_COLUMNS}
            )
            """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS harness_health_scope
                ON harness_health(workflow, workspace, harness)
            """)
        connection.execute("UPDATE schema_meta SET version = 7")

    def _migrate_v7_to_v8(self, connection: sqlite3.Connection) -> None:
        self._ensure_v8_columns(connection)
        connection.execute("UPDATE schema_meta SET version = 8")

    @staticmethod
    def _ensure_v8_columns(connection: sqlite3.Connection) -> None:
        # v7 databases may already have the health table but predate the
        # workspace and probe fencing columns.  The checks make restart safe.
        Store._add_column_if_missing(connection, "jobs", "workspace", "TEXT")
        Store._add_column_if_missing(
            connection,
            "harness_health",
            "revision",
            "INTEGER NOT NULL DEFAULT 0",
        )

    @staticmethod
    def _add_column_if_missing(
        connection: sqlite3.Connection,
        table: str,
        column: str,
        declaration: str,
    ) -> None:
        columns = {
            str(row["name"]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def enqueue(self, job: NewJob) -> tuple[int, bool]:
        if isinstance(job.max_attempts, bool) or job.max_attempts < 1:
            raise StoreError("max_attempts_invalid")
        now = time.time()
        completion_policy = _completion_policy(job.receipt, job.completion_policy)
        with self._transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO jobs(
                    workflow, workspace, title, harness, prompt, dedupe_key, placement, state,
                    attempts, max_attempts, available_at, receipt_kind, receipt_value,
                    completion_policy, verification_class, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workflow, dedupe_key) DO NOTHING
                """,
                (
                    job.workflow,
                    job.workspace,
                    job.title,
                    job.harness.value,
                    job.prompt,
                    job.dedupe_key,
                    job.placement.value if job.placement is not None else None,
                    JobState.PENDING.value,
                    job.max_attempts,
                    now,
                    job.receipt.kind.value if job.receipt is not None else None,
                    job.receipt.value if job.receipt is not None else None,
                    completion_policy.value,
                    VerificationClass.UNVERIFIED.value,
                    now,
                    now,
                ),
            )
            if cursor.rowcount == 1:
                if cursor.lastrowid is None:
                    raise StoreError("job_id_missing")
                add_dependencies(
                    connection,
                    cursor.lastrowid,
                    job.depends_on,
                    job.workflow,
                    job.workspace,
                )
                return cursor.lastrowid, True
            row = connection.execute(
                """
                SELECT id, workspace, title, harness, prompt, placement,
                       receipt_kind, receipt_value,
                       completion_policy
                FROM jobs WHERE workflow = ? AND dedupe_key = ?
                """,
                (job.workflow, job.dedupe_key),
            ).fetchone()
            if row is None:
                raise StoreError("dedupe_lookup_failed")
            if not _job_contract_matches(row, job) or dependencies(
                connection, int(row["id"])
            ) != tuple(sorted(set(job.depends_on))):
                raise StoreError("dedupe_contract_conflict")
            return int(row["id"]), False

    def existing_job_for_enqueue(
        self,
        workflow: str,
        dedupe_key: str,
        *,
        title: str,
        prompt: str,
        harness: Harness | None,
        placement: PlacementTarget | None,
        receipt: TaskReceipt | None,
        completion_policy: CompletionPolicy | None = None,
        workspace: str | None = None,
        depends_on: tuple[int, ...] = (),
    ) -> tuple[int, Harness] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id, workspace, title, harness, prompt, placement,
                       receipt_kind, receipt_value,
                       completion_policy
                FROM jobs WHERE workflow = ? AND dedupe_key = ?
                """,
                (workflow, dedupe_key),
            ).fetchone()
            prior_dependencies = dependencies(connection, int(row["id"])) if row else ()
        if row is None:
            return None
        if prior_dependencies != tuple(
            sorted(set(depends_on))
        ) or not _partial_job_contract_matches(
            row,
            title=title,
            prompt=prompt,
            harness=harness,
            placement=placement,
            receipt=receipt,
            completion_policy=completion_policy,
            workspace=workspace,
        ):
            raise StoreError("dedupe_contract_conflict")
        return int(row["id"]), Harness(str(row["harness"]))

    def existing_job(
        self,
        workflow: str,
        dedupe_key: str,
    ) -> tuple[int, Harness] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, harness FROM jobs WHERE workflow = ? AND dedupe_key = ?",
                (workflow, dedupe_key),
            ).fetchone()
        if row is None:
            return None
        return int(row["id"]), Harness(str(row["harness"]))

    def claim(
        self,
        workflow: str,
        *,
        limit: int,
        lease_seconds: int,
        slot_names: Mapping[str, Sequence[str]] | None = None,
        slot_limits: Mapping[str, int] | None = None,
        allowed_harnesses: Iterable[Harness] | None = None,
        workspace: str | None = None,
        require_fresh_health: bool = False,
        include_legacy: bool = False,
        static_validator: Callable[[str], bool] | None = None,
        allowed_job_ids: set[int] | None = None,
    ) -> list[ClaimedJob]:
        if limit <= 0:
            return []
        if isinstance(lease_seconds, bool) or lease_seconds <= 0:
            raise StoreError("lease_seconds_invalid")
        if require_fresh_health and workspace is None:
            raise StoreError("health_workspace_required")
        now = time.time()
        lease_until = now + lease_seconds
        allowed_values = (
            None if allowed_harnesses is None else {harness.value for harness in allowed_harnesses}
        )
        claimed: list[ClaimedJob] = []
        with self._transaction() as connection:
            slots = self._busy_slots(
                connection,
                workflow,
                now,
                workspace=workspace,
                include_legacy=include_legacy,
            )
            candidates = self._claim_candidates(
                connection,
                workflow,
                now,
                workspace=workspace,
                include_legacy=include_legacy,
            )
            for row in candidates:
                if (
                    allowed_job_ids is not None
                    and row["state"] == "pending"
                    and int(row["id"]) not in allowed_job_ids
                ):
                    continue
                job = self._claim_candidate(
                    connection,
                    row,
                    now=now,
                    lease_until=lease_until,
                    allowed_values=allowed_values,
                    slot_names=slot_names,
                    slot_limits=slot_limits,
                    slots=slots,
                    health_workspace=workspace if require_fresh_health else None,
                    static_validator=static_validator,
                )
                if job is None:
                    continue
                claimed.append(job)
                if len(claimed) >= limit:
                    break
        return claimed

    @staticmethod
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
        scope, scope_parameters = _workspace_clause(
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

    @staticmethod
    def _claim_candidates(
        connection: sqlite3.Connection,
        workflow: str,
        now: float,
        *,
        workspace: str | None = None,
        include_legacy: bool = False,
    ) -> list[sqlite3.Row]:
        query = """
            SELECT jobs.* FROM jobs AS jobs
            WHERE jobs.workflow = ?
              AND jobs.placement IS NOT NULL
              AND (
                (jobs.state = ? AND jobs.available_at <= ? AND jobs.attempts < jobs.max_attempts)
                OR (jobs.state = ? AND jobs.lease_until <= ?)
              )
              AND (jobs.state = 'running' OR (
                NOT EXISTS (
                    SELECT 1 FROM job_dependencies d JOIN jobs p ON p.id = d.prerequisite_id
                    WHERE d.job_id = jobs.id
                      AND (p.state != 'succeeded' OR p.task_verified IS NOT 1)
                ) AND NOT EXISTS (
                    SELECT 1 FROM supervision_gates g
                    WHERE g.job_id = jobs.id AND g.status != 'resolved'
                )
              ))
        """
        parameters: tuple[object, ...] = (
            workflow,
            JobState.PENDING.value,
            now,
            JobState.RUNNING.value,
            now,
        )
        scope, scope_parameters = _workspace_clause(
            workspace,
            include_legacy=include_legacy,
        )
        query += scope
        parameters += scope_parameters
        query += " ORDER BY CASE WHEN state = 'running' THEN 0 ELSE 1 END, created_at, id"
        return connection.execute(query, parameters).fetchall()

    @staticmethod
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
    ) -> ClaimedJob | None:
        harness_value = str(row["harness"])
        placement_value = str(row["placement"])
        if allowed_values is not None and harness_value not in allowed_values:
            return None
        if static_validator is not None:
            try:
                if not static_validator(harness_value):
                    return None
            except Exception:
                return None
        if health_workspace is not None and not Store._fresh_health(
            connection,
            workflow=str(row["workflow"]),
            workspace=health_workspace,
            harness=harness_value,
            now=now,
        ):
            return None
        names = _candidate_slot_names(row, harness_value, placement_value, slot_names)
        limit = (
            slot_limits.get(harness_value, len(names)) if slot_limits is not None else len(names)
        )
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
        agent_name = next(
            (name for name in names if name not in slots.owners),
            None,
        )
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

    @staticmethod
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

    def record_attempt_progress(
        self,
        job: ClaimedJob,
        progress: AttemptProgress,
    ) -> None:
        with self._transaction() as connection:
            recorded = AttemptLedger.record_progress(
                connection,
                job,
                progress,
                now=time.time(),
            )
        if not recorded:
            raise StoreError("job_lease_lost")

    def record_outcome(self, job: ClaimedJob, outcome: DispatchOutcome) -> JobState:
        with self._transaction() as connection:
            state, recorded = AttemptLedger.record_outcome(
                connection,
                job,
                outcome,
                resume=False,
                now=time.time(),
            )
        if not recorded:
            raise StoreError("job_lease_lost")
        return state

    def attempt_phase(self, attempt_id: int) -> AttemptPhase:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT phase FROM job_attempts WHERE id = ?",
                (attempt_id,),
            ).fetchone()
        if row is None:
            raise StoreError("current_attempt_missing")
        return AttemptPhase(str(row["phase"]))

    def status_counts(
        self,
        workflow: str,
        *,
        allowed_harnesses: Iterable[Harness] | None = None,
        workspace: str | Path | None = None,
        include_legacy: bool = False,
    ) -> dict[str, int]:
        counts = {state.value: 0 for state in JobState}
        allowed_values = (
            None if allowed_harnesses is None else {harness.value for harness in allowed_harnesses}
        )
        query = "SELECT state, harness, workspace FROM jobs AS jobs WHERE jobs.workflow = ?"
        parameters: tuple[object, ...] = (workflow,)
        scope, scope_parameters = _workspace_clause(
            workspace,
            include_legacy=include_legacy,
        )
        query += scope
        parameters += scope_parameters
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        for row in rows:
            if allowed_values is None or str(row["harness"]) in allowed_values:
                counts[str(row["state"])] += 1
        return counts

    def harness_health_rows(
        self,
        workflow: str,
        workspace: str | Path,
        *,
        harnesses: Iterable[Harness] | None = None,
    ) -> list[dict[str, object]]:
        """Read privacy-safe health rows for one workflow/workspace scope."""
        values = None if harnesses is None else tuple(harness.value for harness in harnesses)
        query = """
            SELECT workflow, workspace, harness, status, reason, source,
                   observed_at, revision, expires_at, cooldown_until, retryable_failures,
                   probe_lease_until, probe_owner
            FROM harness_health
            WHERE workflow = ? AND workspace = ?
        """
        workspace_key = str(workspace)
        parameters: tuple[object, ...] = (workflow, workspace_key)
        if values is not None and not values:
            return []
        if values is not None:
            placeholders = ", ".join("?" for _ in values)
            query += f" AND harness IN ({placeholders})"
            parameters += values
        query += " ORDER BY harness"
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [dict(row) for row in rows]

    def upsert_harness_health(
        self,
        *,
        workflow: str,
        workspace: str | Path,
        harness: Harness,
        status: str,
        reason: str,
        source: str,
        observed_at: float,
        expires_at: float | None,
        cooldown_until: float | None,
        retryable_failures: int,
        probe_lease_until: float | None = None,
        probe_owner: str | None = None,
        expected_revision: int | None = None,
        expected_owner: str | None = None,
        clear_probe_lease: bool = False,
        revision: int | None = None,
        owner: str | None = None,
    ) -> bool:
        """Write health evidence with monotonic timestamp and optional fencing.

        A caller with a probe lease must provide both the revision returned by
        ``acquire_harness_probe_lease`` and its owner.  Lease completion then
        updates only that exact generation.  Unfenced writes are accepted only
        when their observation timestamp is newer than the persisted row.
        """
        expected_revision, expected_owner, probe_owner = _normalize_health_write_fence(
            expected_revision=expected_revision,
            expected_owner=expected_owner,
            probe_owner=probe_owner,
            revision=revision,
            owner=owner,
        )
        workspace_key = str(workspace)
        with self._transaction() as connection:
            existing = connection.execute(
                """
                SELECT revision, observed_at, probe_owner, status, source
                FROM harness_health
                WHERE workflow = ? AND workspace = ? AND harness = ?
                """,
                (workflow, workspace_key, harness.value),
            ).fetchone()
            if existing is None:
                if expected_revision is not None:
                    return False
                connection.execute(
                    """
                    INSERT INTO harness_health(
                        workflow, workspace, harness, status, reason, source,
                        observed_at, revision, expires_at, cooldown_until,
                        retryable_failures, probe_lease_until, probe_owner
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                    """,
                    (
                        workflow,
                        workspace_key,
                        harness.value,
                        status,
                        reason,
                        source,
                        observed_at,
                        expires_at,
                        cooldown_until,
                        retryable_failures,
                        probe_lease_until,
                        probe_owner,
                    ),
                )
                return True

            current_revision = int(existing["revision"])
            if not _health_row_accepts_write(
                existing,
                observed_at=observed_at,
                expected_revision=expected_revision,
                expected_owner=expected_owner,
            ):
                return False
            cursor = connection.execute(
                *_health_update_statement(
                    workflow=workflow,
                    workspace=workspace_key,
                    harness=harness,
                    status=status,
                    reason=reason,
                    source=source,
                    observed_at=observed_at,
                    expires_at=expires_at,
                    cooldown_until=cooldown_until,
                    retryable_failures=retryable_failures,
                    probe_lease_until=probe_lease_until,
                    probe_owner=probe_owner,
                    current_revision=current_revision,
                    expected_owner=expected_owner,
                    clear_probe_lease=(
                        clear_probe_lease
                        or (
                            expected_revision is None
                            and probe_owner is None
                            and probe_lease_until is None
                        )
                    ),
                )
            )
        return cursor.rowcount == 1

    def ensure_harness_health(
        self,
        *,
        workflow: str,
        workspace: str | Path,
        harness: Harness,
        observed_at: float,
    ) -> None:
        """Create the unknown baseline without overwriting a concurrent probe lease."""
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO harness_health(
                    workflow, workspace, harness, status, reason, source,
                    observed_at, retryable_failures
                ) VALUES (?, ?, ?, 'unknown', 'health_unknown', 'none', ?, 0)
                ON CONFLICT(workflow, workspace, harness) DO NOTHING
                """,
                (workflow, str(workspace), harness.value, observed_at),
            )

    def acquire_harness_probe(
        self,
        *,
        workflow: str,
        workspace: str | Path,
        harness: Harness,
        owner: str,
        now: float,
        lease_seconds: float,
        force: bool = False,
    ) -> bool:
        """Atomically reserve one readiness refresh without touching task leases."""
        return (
            self.acquire_harness_probe_lease(
                workflow=workflow,
                workspace=str(workspace),
                harness=harness,
                owner=owner,
                now=now,
                lease_seconds=lease_seconds,
                force=force,
            )
            is not None
        )

    def acquire_harness_probe_lease(
        self,
        *,
        workflow: str,
        workspace: str,
        harness: Harness,
        owner: str,
        now: float,
        lease_seconds: float,
        force: bool = False,
    ) -> HarnessProbeLease | None:
        """Reserve a probe and return its immutable revision/owner fence."""
        if not owner:
            raise StoreError("health_owner_required")
        if (
            isinstance(lease_seconds, bool)
            or not math.isfinite(lease_seconds)
            or lease_seconds <= 0
        ):
            raise StoreError("health_lease_seconds_invalid")
        lease_until = now + lease_seconds
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO harness_health(
                    workflow, workspace, harness, status, reason, source,
                    observed_at, revision, retryable_failures
                ) VALUES (?, ?, ?, 'unknown', 'health_unknown', 'none', ?, 0, 0)
                ON CONFLICT(workflow, workspace, harness) DO NOTHING
                """,
                (workflow, str(workspace), harness.value, now),
            )
            row = connection.execute(
                """
                SELECT status, expires_at, cooldown_until, probe_lease_until,
                       probe_owner, revision
                FROM harness_health
                WHERE workflow = ? AND workspace = ? AND harness = ?
                """,
                (workflow, str(workspace), harness.value),
            ).fetchone()
            active_until = row["probe_lease_until"] if row is not None else None
            if row is not None:
                status = str(row["status"])
                expires_at = row["expires_at"]
                cooldown_until = row["cooldown_until"]
                if (
                    not force
                    and status == "ready"
                    and isinstance(expires_at, (int, float))
                    and expires_at > now
                ):
                    return None
                if (
                    not force
                    and status in {"degraded", "unavailable"}
                    and isinstance(cooldown_until, (int, float))
                    and cooldown_until > now
                ):
                    return None
            if isinstance(active_until, (int, float)) and active_until > now:
                return None
            revision = int(row["revision"]) if row is not None else 0
            cursor = connection.execute(
                """
                UPDATE harness_health
                SET probe_lease_until = ?, probe_owner = ?, revision = revision + 1
                WHERE workflow = ? AND workspace = ? AND harness = ?
                  AND revision = ?
                """,
                (lease_until, owner, workflow, str(workspace), harness.value, revision),
            )
            if cursor.rowcount != 1:
                return None
        return HarnessProbeLease(revision + 1, owner, lease_until)

    def release_harness_probe(
        self,
        *,
        workflow: str,
        workspace: str | Path,
        harness: Harness,
        owner: str,
        expected_revision: int | None = None,
    ) -> None:
        query = """
            UPDATE harness_health
            SET probe_lease_until = NULL, probe_owner = NULL
            WHERE workflow = ? AND workspace = ? AND harness = ?
              AND probe_owner = ?
        """
        params: list[object] = [workflow, str(workspace), harness.value, owner]
        if expected_revision is not None:
            query += " AND revision = ?"
            params.append(expected_revision)
        with self._transaction() as connection:
            connection.execute(query, params)

    def pending_harnesses(
        self,
        workflow: str,
        *,
        workspace: str | None = None,
        include_legacy: bool = False,
    ) -> tuple[Harness, ...]:
        query = """
            SELECT DISTINCT jobs.harness FROM jobs AS jobs
            WHERE jobs.workflow = ? AND jobs.state = ?
        """
        parameters: tuple[object, ...] = (workflow, JobState.PENDING.value)
        scope, scope_parameters = _workspace_clause(
            workspace,
            include_legacy=include_legacy,
        )
        query += scope
        parameters += scope_parameters
        query += " ORDER BY harness"
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return tuple(Harness(str(row["harness"])) for row in rows)

    def migrate_legacy_workspace(self, workflow: str, workspace: str | Path) -> int:
        """Bind unscoped legacy jobs to an operator-selected workspace."""
        workspace_key = str(workspace)
        now = time.time()
        with self._transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs
                SET workspace = ?, updated_at = ?
                WHERE workflow = ? AND workspace IS NULL
                """,
                (workspace_key, now, workflow),
            )
        return cursor.rowcount

    def claim_blocked_for_resume(
        self,
        workflow: str,
        job_id: int,
        *,
        lease_seconds: int,
        workspace: str | Path | None = None,
        include_legacy: bool = False,
    ) -> tuple[ClaimedJob, str]:
        now = time.time()
        with self._transaction() as connection:
            if workspace is not None and not self._job_in_workspace(
                connection,
                workflow,
                job_id,
                str(workspace),
                include_legacy=include_legacy,
            ):
                raise StoreError("job_not_found")
            return AttemptLedger.claim_resume(
                connection,
                workflow,
                job_id,
                lease_seconds=lease_seconds,
                now=now,
            )

    def record_resume_outcome(
        self,
        job: ClaimedJob,
        outcome: DispatchOutcome,
    ) -> JobState:
        with self._transaction() as connection:
            state, recorded = AttemptLedger.record_outcome(
                connection,
                job,
                outcome,
                resume=True,
                now=time.time(),
            )
        if not recorded:
            raise StoreError("job_lease_lost")
        return state

    def retry_failed(
        self,
        workflow: str,
        job_id: int,
        *,
        extra_attempts: int = 1,
        workspace: str | Path | None = None,
        include_legacy: bool = False,
    ) -> dict[str, object]:
        if not 1 <= extra_attempts <= 10:
            raise StoreError("extra_attempts_out_of_range")
        now = time.time()
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT id, workspace, state, attempts, max_attempts
                FROM jobs WHERE workflow = ? AND id = ?
                """,
                (workflow, job_id),
            ).fetchone()
            if row is None:
                raise StoreError("job_not_found")
            if workspace is not None and not _workspace_matches(
                row["workspace"],
                str(workspace),
                include_legacy=include_legacy,
                has_scoped_jobs=self._has_scoped_jobs(connection, workflow),
            ):
                raise StoreError("job_not_found")
            if row["state"] != JobState.FAILED.value:
                raise StoreError("job_not_retryable")
            max_attempts = int(row["max_attempts"]) + extra_attempts
            connection.execute(
                """
                UPDATE jobs
                SET state = ?, max_attempts = ?, available_at = ?, lease_until = NULL,
                    agent_name = NULL, execution_path = NULL, herdr_workspace_id = NULL,
                    current_attempt_id = NULL,
                    error_code = NULL, error_summary = NULL, agent_settled = NULL,
                    task_verified = NULL, verification_class = ?, completion_status = NULL,
                    completion_evidence_summary = NULL, completion_error_code = NULL,
                    correlation_id = NULL, updated_at = ?
                WHERE id = ?
                """,
                (
                    JobState.PENDING.value,
                    max_attempts,
                    now,
                    VerificationClass.UNVERIFIED.value,
                    now,
                    job_id,
                ),
            )
        return {
            "job_id": job_id,
            "state": JobState.PENDING.value,
            "attempts": int(row["attempts"]),
            "max_attempts": max_attempts,
        }

    @staticmethod
    def _has_scoped_jobs(connection: sqlite3.Connection, workflow: str) -> bool:
        row = connection.execute(
            "SELECT 1 FROM jobs WHERE workflow = ? AND workspace IS NOT NULL LIMIT 1",
            (workflow,),
        ).fetchone()
        return row is not None

    @classmethod
    def _job_in_workspace(
        cls,
        connection: sqlite3.Connection,
        workflow: str,
        job_id: int,
        workspace: str,
        *,
        include_legacy: bool,
    ) -> bool:
        row = connection.execute(
            "SELECT workspace FROM jobs WHERE workflow = ? AND id = ?",
            (workflow, job_id),
        ).fetchone()
        return row is not None and _workspace_matches(
            row["workspace"],
            workspace,
            include_legacy=include_legacy,
            has_scoped_jobs=cls._has_scoped_jobs(connection, workflow),
        )

    def jobs(
        self,
        workflow: str,
        *,
        workspace: str | Path | None = None,
        include_legacy: bool = False,
    ) -> list[dict[str, object]]:
        query = """
                SELECT jobs.id, jobs.workspace, jobs.title, jobs.harness, jobs.placement,
                       jobs.dedupe_key,
                       jobs.state,
                       jobs.attempts, jobs.max_attempts, jobs.agent_name,
                       jobs.error_code, jobs.execution_path, jobs.herdr_workspace_id,
                       jobs.receipt_kind, jobs.receipt_value, jobs.agent_settled,
                       jobs.task_verified, jobs.error_summary, jobs.correlation_id,
                       jobs.completion_policy, jobs.verification_class,
                       jobs.completion_status, jobs.completion_evidence_summary,
                       jobs.completion_error_code, jobs.current_attempt_id,
                       job_attempts.phase AS attempt_phase
                FROM jobs AS jobs
                LEFT JOIN job_attempts ON job_attempts.id = jobs.current_attempt_id
                WHERE jobs.workflow = ?
        """
        parameters: tuple[object, ...] = (workflow,)
        scope, scope_parameters = _workspace_clause(
            workspace,
            include_legacy=include_legacy,
        )
        query += scope
        parameters += scope_parameters
        query += " ORDER BY jobs.id"
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
            dependency_map = {
                int(row["id"]): dependencies(connection, int(row["id"])) for row in rows
            }
        jobs = [dict(row) for row in rows]
        for job in jobs:
            job["depends_on"] = list(dependency_map[int(str(job["id"]))])
            job["agent_settled"] = _nullable_bool(job["agent_settled"])
            job["task_verified"] = _nullable_bool(job["task_verified"])
        return jobs

    def created_agent_panes(
        self,
        workflow: str,
        *,
        workspace: str | Path | None = None,
        include_legacy: bool = False,
    ) -> dict[str, str]:
        return _created_agent_panes(
            self,
            workflow,
            workspace=workspace,
            include_legacy=include_legacy,
        )

    def unplaced_jobs(
        self,
        workflow: str,
        *,
        allowed_harnesses: Iterable[Harness] | None = None,
        workspace: str | Path | None = None,
        include_legacy: bool = False,
    ) -> list[dict[str, object]]:
        return _unplaced_jobs(
            self,
            workflow,
            allowed_harnesses=allowed_harnesses,
            workspace=workspace,
            include_legacy=include_legacy,
        )

    def set_placement(
        self,
        job_id: int,
        placement: PlacementTarget,
    ) -> None:
        now = time.time()
        with self._transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs
                SET placement = ?, updated_at = ?
                WHERE id = ? AND state = ? AND attempts = 0 AND placement IS NULL
                """,
                (
                    placement.value,
                    now,
                    job_id,
                    JobState.PENDING.value,
                ),
            )
            if cursor.rowcount != 1:
                raise StoreError("job_placement_not_assignable")

    def metadata_float(self, key: str) -> float | None:
        return _metadata_float(self, key)

    def set_metadata_float(self, key: str, value: float) -> None:
        _set_metadata_float(self, key, value)

    def reserve_planner_run(
        self,
        workflow: str,
        interval_seconds: int,
        *,
        now: float | None = None,
        workspace: str | Path | None = None,
    ) -> bool:
        return _reserve_planner_run(
            self,
            workflow,
            interval_seconds,
            now=now,
            workspace=workspace,
        )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA journal_mode = WAL")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
