"""Regression tests for verified implicit state machine, lease, and recovery fixes."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from herdr_orchestrator.attempts import AttemptLedger, StoreError
from herdr_orchestrator.cli import probe_harness_readiness
from herdr_orchestrator.completion import (
    CompletionPolicy,
    VerificationClass,
    compatible_completion,
    lines_after_snapshot,
    verify_legacy_receipt,
)
from herdr_orchestrator.config import load_workflow
from herdr_orchestrator.dashboard.observer import HerdrObservation, QueueObservation
from herdr_orchestrator.dashboard.projector import RuntimeProjector
from herdr_orchestrator.delivery import MAX_PROXY_ROUNDS, StandardizedDelivery
from herdr_orchestrator.delivery_protocol import (
    AcceptanceResult,
    DeliveryPlan,
    DeliveryTicket,
    TicketReceipt,
)
from herdr_orchestrator.git_workspace import GitWorkspace, GitWorkspaceError
from herdr_orchestrator.harness_health import HarnessHealth, HarnessHealthStatus
from herdr_orchestrator.herdr import HerdrTransport
from herdr_orchestrator.herdr_layout import HerdrLayout
from herdr_orchestrator.model import (
    AgentState,
    AttemptPhase,
    AttemptProgress,
    DispatchContext,
    DispatchOutcome,
    Harness,
    JobState,
    NewJob,
    PlacementTarget,
    ReceiptKind,
    TaskReceipt,
    WayfinderMode,
)
from herdr_orchestrator.planner import PlannerOutputError, load_planner_tasks
from herdr_orchestrator.protocol import TransportError
from herdr_orchestrator.runner import Coordinator, _DispatchDeadlineExceeded
from herdr_orchestrator.selection import select_controller_harness
from herdr_orchestrator.store import Store
from herdr_orchestrator.topology import TopologyDecisionError, load_topology_decision
from herdr_orchestrator.tracker import GithubTracker, LocalMarkdownTracker, tracker_markers

REPO_ROOT = Path(__file__).resolve().parents[1]


def _json_proc(payload: dict[str, object]) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["herdr"], 0, json.dumps({"result": payload}), "")


def _err_proc(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["herdr"], 1, "", json.dumps({"error": {"code": code}}))


class _ScriptedRunner:
    def __init__(self, responses: list[subprocess.CompletedProcess[str] | Exception]) -> None:
        self.responses = list(responses)
        self.calls: list[list[str]] = []

    def __call__(
        self,
        argv: list[str],
        *,
        cwd: str,
        timeout: float | None,
    ) -> subprocess.CompletedProcess[str]:
        del cwd, timeout
        self.calls.append(list(argv))
        if not self.responses:
            raise AssertionError(f"unexpected command: {argv}")
        next_item = self.responses.pop(0)
        if isinstance(next_item, Exception):
            raise next_item
        return next_item


def _job(key: str, *, harness: Harness = Harness.CODEX, max_attempts: int = 2) -> NewJob:
    return NewJob(
        workflow="example",
        title=f"Task {key}",
        harness=harness,
        prompt=f"Do {key}",
        dedupe_key=key,
        max_attempts=max_attempts,
        placement=PlacementTarget.TAB,
        workspace="/workspace",
    )


class StoreAndAttemptStateMachineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.store = Store(self.root / "state.db")
        self.store.initialize()

    def test_v4_migration_active_running_job_enters_attention_on_recovery(self) -> None:
        db_path = self.root / "v4-running.db"
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.executescript("""
                CREATE TABLE schema_meta (version INTEGER NOT NULL);
                INSERT INTO schema_meta(version) VALUES (4);
                CREATE TABLE jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workflow TEXT NOT NULL,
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
                    agent_settled INTEGER,
                    task_verified INTEGER,
                    error_summary TEXT,
                    correlation_id TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(workflow, dedupe_key)
                );
                CREATE TABLE receipts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER NOT NULL,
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
                    error_summary TEXT,
                    correlation_id TEXT,
                    observed_at REAL NOT NULL
                );
                CREATE TABLE metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                INSERT INTO jobs(
                    workflow, title, harness, prompt, dedupe_key, placement, state,
                    attempts, max_attempts, available_at, lease_until, agent_name,
                    correlation_id, created_at, updated_at
                ) VALUES (
                    'example', 'In-flight v4', 'codex', 'work', 'v4-run', 'tab', 'running',
                    1, 3, 1.0, 50.0, 'ho-codex', 'corr-1', 1.0, 2.0
                );
                """)
        migrated = Store(db_path)
        migrated.initialize()
        with patch("herdr_orchestrator.store.time.time", return_value=60.0):
            recovered = migrated.claim("example", limit=1, lease_seconds=60)[0]
        self.assertTrue(recovered.recovery)
        self.assertEqual(recovered.phase, AttemptPhase.RUNTIME_ACQUIRED)
        assert recovered.runtime is not None
        runner = _ScriptedRunner(
            [_json_proc({"agent": {"agent": "codex", "agent_status": "idle"}})]
        )
        transport = HerdrTransport(
            "example",
            self.root,
            environ={"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "w1"},
            runner=runner,
            sleeper=lambda _: None,
            settled_confirmation_polls=0,
        )
        outcome = transport.recover(
            Harness.CODEX,
            "work",
            timeout_seconds=10,
            agent_name=recovered.agent_name,
            context=DispatchContext(PlacementTarget.TAB, "In-flight v4", "v4-run"),
            runtime=recovered.runtime,
        )
        self.assertEqual(outcome.error_code, "unsafe_turn_adoption")
        self.assertFalse(outcome.agent_settled)

    def test_unfenced_health_write_clears_superseded_probe_lease(self) -> None:
        lease = self.store.acquire_harness_probe_lease(
            workflow="wf",
            workspace="/ws",
            harness=Harness.CODEX,
            owner="probe-1",
            now=100.0,
            lease_seconds=30.0,
        )
        assert lease is not None
        written = self.store.upsert_harness_health(
            workflow="wf",
            workspace="/ws",
            harness=Harness.CODEX,
            status="degraded",
            reason="herdr_timeout",
            source="dispatch",
            observed_at=105.0,
            expires_at=None,
            cooldown_until=110.0,
            retryable_failures=1,
        )
        self.assertTrue(written)
        row = self.store.harness_health_rows("wf", "/ws")[0]
        self.assertIsNone(row["probe_owner"])
        self.assertIsNone(row["probe_lease_until"])
        next_lease = self.store.acquire_harness_probe_lease(
            workflow="wf",
            workspace="/ws",
            harness=Harness.CODEX,
            owner="probe-2",
            now=106.0,
            lease_seconds=30.0,
            force=True,
        )
        self.assertIsNotNone(next_lease)

    def test_probe_lease_forbids_same_owner_takeover_and_fences_release(self) -> None:
        first = self.store.acquire_harness_probe_lease(
            workflow="wf",
            workspace="/ws",
            harness=Harness.CODEX,
            owner="same-owner",
            now=100.0,
            lease_seconds=30.0,
        )
        assert first is not None
        duplicate = self.store.acquire_harness_probe_lease(
            workflow="wf",
            workspace="/ws",
            harness=Harness.CODEX,
            owner="same-owner",
            now=105.0,
            lease_seconds=30.0,
        )
        self.assertIsNone(duplicate)
        second = self.store.acquire_harness_probe_lease(
            workflow="wf",
            workspace="/ws",
            harness=Harness.CODEX,
            owner="same-owner",
            now=135.0,
            lease_seconds=30.0,
        )
        assert second is not None
        self.store.release_harness_probe(
            workflow="wf",
            workspace="/ws",
            harness=Harness.CODEX,
            owner="same-owner",
            expected_revision=first.revision,
        )
        row = self.store.harness_health_rows("wf", "/ws")[0]
        self.assertEqual(row["probe_owner"], "same-owner")
        self.assertEqual(row["revision"], second.revision)

    def test_health_write_rejects_owner_without_revision_and_duplicate_rev0_timestamp(self) -> None:
        with self.assertRaisesRegex(StoreError, "health_revision_required"):
            self.store.upsert_harness_health(
                workflow="wf",
                workspace="/ws",
                harness=Harness.CODEX,
                status="ready",
                reason="readiness_ready",
                source="doctor",
                observed_at=100.0,
                expires_at=200.0,
                cooldown_until=None,
                retryable_failures=0,
                expected_owner="probe-1",
            )
        self.assertTrue(
            self.store.upsert_harness_health(
                workflow="wf",
                workspace="/ws",
                harness=Harness.CODEX,
                status="ready",
                reason="readiness_ready",
                source="doctor",
                observed_at=100.0,
                expires_at=200.0,
                cooldown_until=None,
                retryable_failures=0,
            )
        )
        self.assertFalse(
            self.store.upsert_harness_health(
                workflow="wf",
                workspace="/ws",
                harness=Harness.CODEX,
                status="degraded",
                reason="herdr_timeout",
                source="dispatch",
                observed_at=100.0,
                expires_at=None,
                cooldown_until=160.0,
                retryable_failures=1,
            )
        )

    def test_attempt_phase_graph_forbids_outcome_committed_to_runtime_acquired_and_checks_seq(
        self,
    ) -> None:
        self.store.enqueue(_job("phase-check"))
        claimed = self.store.claim("example", limit=1, lease_seconds=60)[0]
        with self.assertRaisesRegex(StoreError, "job_lease_lost"):
            self.store.record_attempt_progress(
                replace(claimed, operation_sequence=99),
                AttemptProgress(AttemptPhase.RUNTIME_ACQUIRED, claimed.agent_name),
            )
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute(
                "UPDATE job_attempts SET phase = ? WHERE id = ?",
                (AttemptPhase.OUTCOME_COMMITTED.value, claimed.attempt_id),
            )
        with self.assertRaisesRegex(StoreError, "attempt_phase_invalid"):
            self.store.record_attempt_progress(
                claimed,
                AttemptProgress(AttemptPhase.RUNTIME_ACQUIRED, claimed.agent_name),
            )

    def test_resume_outcome_preserves_workspace_metadata_and_retry_failed_clears_it(self) -> None:
        job_id, _ = self.store.enqueue(_job("meta-check", max_attempts=1))
        claimed = self.store.claim("example", limit=1, lease_seconds=60)[0]
        self.store.record_outcome(
            claimed,
            DispatchOutcome(
                claimed.agent_name,
                AgentState.BLOCKED,
                False,
                "w1:p2",
                "agent_blocked",
                execution_path="/workspace",
                herdr_workspace_id="w1",
            ),
        )
        resumed, _ = self.store.claim_blocked_for_resume("example", job_id, lease_seconds=60)
        self.store.record_resume_outcome(
            resumed,
            DispatchOutcome(
                resumed.agent_name,
                AgentState.BLOCKED,
                True,
                "w1:p2",
                "agent_blocked",
                execution_path=None,
                herdr_workspace_id=None,
            ),
        )
        row = self.store.jobs("example")[0]
        self.assertEqual(row["execution_path"], "/workspace")
        self.assertEqual(row["herdr_workspace_id"], "w1")

        failed_id, _ = self.store.enqueue(
            _job("retry-clean", harness=Harness.DROID, max_attempts=1)
        )
        failed_claim = self.store.claim("example", limit=1, lease_seconds=60)[0]
        self.store.record_outcome(
            failed_claim,
            DispatchOutcome(
                failed_claim.agent_name,
                AgentState.UNKNOWN,
                False,
                "w1:p3",
                "agent_provider_failed",
                execution_path="/workspace",
                herdr_workspace_id="w1",
            ),
        )
        self.store.retry_failed("example", failed_id, extra_attempts=1)
        retried_row = next(item for item in self.store.jobs("example") if item["id"] == failed_id)
        self.assertIsNone(retried_row["current_attempt_id"])
        self.assertIsNone(retried_row["agent_name"])
        self.assertIsNone(retried_row["attempt_phase"])

        with self.assertRaisesRegex(StoreError, "max_attempts_invalid"):
            self.store.enqueue(_job("bad-max", max_attempts=0))
        with self.assertRaisesRegex(StoreError, "lease_seconds_invalid"):
            self.store.claim("example", limit=1, lease_seconds=0)
        with self.assertRaisesRegex(StoreError, "health_lease_seconds_invalid"):
            self.store.acquire_harness_probe_lease(
                workflow="wf",
                workspace="/ws",
                harness=Harness.CODEX,
                owner="p",
                now=1.0,
                lease_seconds=float("nan"),
            )

    def test_start_resume_cas_refuses_attention_row(self) -> None:
        job_id, _ = self.store.enqueue(_job("cas-resume"))
        claimed = self.store.claim("example", limit=1, lease_seconds=60)[0]
        self.store.record_outcome(
            claimed,
            DispatchOutcome(
                claimed.agent_name, AgentState.BLOCKED, False, "w1:p2", "agent_blocked"
            ),
        )
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.row_factory = sqlite3.Row
            job = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            attempt = connection.execute(
                "SELECT * FROM job_attempts WHERE id = ?",
                (claimed.attempt_id,),
            ).fetchone()
            connection.execute(
                "UPDATE job_attempts SET phase = ? WHERE id = ?",
                (AttemptPhase.ATTENTION.value, claimed.attempt_id),
            )
            cursor = AttemptLedger._start_resume_operation(
                connection,
                job,
                attempt,
                operation="op-2",
                sequence=1,
                owner="owner-2",
                lease_until=200.0,
                now=100.0,
            )
            self.assertEqual(cursor.rowcount, 0)


class CompletionAndRuntimeStateMachineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.workspace = Path(self.temporary.name).resolve()

    def test_lines_after_snapshot_rejects_stale_receipt_when_prompt_line_changes(self) -> None:
        before = "> \nTurn 1\nRECEIPT-OK\n> "
        after = "> \nTurn 1\nRECEIPT-OK\n> Turn 2\nfailed\n> "
        fresh = lines_after_snapshot(before, after)
        self.assertNotIn("RECEIPT-OK", fresh)
        with self.assertRaisesRegex(TransportError, "task_receipt_missing"):
            verify_legacy_receipt(
                TaskReceipt(ReceiptKind.OUTPUT_PREFIX, "RECEIPT-OK"),
                self.workspace,
                prompt="Run Turn 2",
                output_before=before,
                file_before=None,
                read_output=lambda: after,
            )

    def test_compatible_completion_structured_v2_without_evidence_fails_closed(self) -> None:
        result = compatible_completion(CompletionPolicy.STRUCTURED_V2, True)
        self.assertEqual(result.verification, VerificationClass.VERIFICATION_FAILED)
        self.assertEqual(result.error_code, "completion_evidence_invalid")

    def test_prompt_reconciliation_fails_closed_when_probe_fails_or_seq_regresses(self) -> None:
        agent = {
            "agent": "codex",
            "agent_status": "idle",
            "cwd": str(self.workspace),
            "foreground_cwd": str(self.workspace),
            "interactive_ready": True,
            "pane_id": "w1:p9",
            "state_change_seq": 10,
        }
        runner = _ScriptedRunner(
            [
                _json_proc({"agent": agent}),
                _json_proc({"agent": agent}),
                _err_proc("herdr_timeout"),
                _err_proc("herdr_unavailable"),
            ]
        )
        transport = HerdrTransport(
            "example",
            self.workspace,
            environ={"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "w1"},
            runner=runner,
            sleeper=lambda _: None,
            settled_confirmation_polls=0,
            inspect_runtime_errors=False,
        )
        outcome = transport.dispatch(Harness.CODEX, "inspect", timeout_seconds=10)
        self.assertEqual(outcome.error_code, "unsafe_turn_adoption")
        self.assertFalse(outcome.agent_settled)

        regressed = dict(agent, state_change_seq=4)
        runner2 = _ScriptedRunner(
            [
                _json_proc({"agent": agent}),
                _json_proc({"agent": agent}),
                _json_proc({"agent": regressed}),
            ]
        )
        transport2 = HerdrTransport(
            "example",
            self.workspace,
            environ={"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "w1"},
            runner=runner2,
            sleeper=lambda _: None,
            settled_confirmation_polls=0,
            inspect_runtime_errors=False,
        )
        outcome2 = transport2.dispatch(Harness.CODEX, "inspect", timeout_seconds=10)
        self.assertEqual(outcome2.error_code, "unsafe_turn_adoption")

    def test_prompt_timeout_reconciles_with_raw_runner_after_deadline(self) -> None:
        agent = {
            "agent": "codex",
            "agent_status": "idle",
            "cwd": str(self.workspace),
            "foreground_cwd": str(self.workspace),
            "interactive_ready": True,
            "pane_id": "w1:p9",
            "tab_id": "w1:t1",
            "state_change_seq": 10,
        }
        working = dict(agent, agent_status="working", state_change_seq=11)

        def timeout_prompt(
            argv: list[str],
            *,
            cwd: str,
            timeout: float | None,
        ) -> subprocess.CompletedProcess[str]:
            del cwd, timeout
            if argv[:3] == ["herdr", "tab", "rename"]:
                return _json_proc({"ok": True})
            if argv[:3] == ["herdr", "agent", "prompt"]:
                time.sleep(0.05)
                raise subprocess.TimeoutExpired(argv, 0.01)
            if len(calls) < 2:
                calls.append(argv)
                return _json_proc({"agent": agent})
            calls.append(argv)
            return _json_proc({"agent": working})

        calls: list[list[str]] = []
        progress: list[AttemptPhase] = []
        transport = HerdrTransport(
            "example",
            self.workspace,
            environ={"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "w1"},
            runner=timeout_prompt,
            sleeper=lambda _: None,
            settled_confirmation_polls=0,
            inspect_runtime_errors=False,
        )
        outcome = transport.dispatch(
            Harness.CODEX,
            "inspect",
            timeout_seconds=0.03,
            context=DispatchContext(
                PlacementTarget.TAB,
                "t",
                "k",
                attempt_progress=lambda p: progress.append(p.phase),
            ),
        )
        self.assertIn(AttemptPhase.PROMPT_ACCEPTED, progress)
        self.assertEqual(outcome.error_code, "herdr_timeout")

    def test_confirm_stable_settlement_resets_when_sequence_bounces(self) -> None:
        agent = {
            "agent": "codex",
            "agent_status": "idle",
            "cwd": str(self.workspace),
            "foreground_cwd": str(self.workspace),
            "interactive_ready": True,
            "pane_id": "w1:p9",
            "state_change_seq": 1,
        }
        runner = _ScriptedRunner(
            [
                _json_proc({"agent": agent}),
                _json_proc({"agent": agent}),
                _json_proc({"agent": dict(agent, agent_status="done", state_change_seq=2)}),
                _json_proc({"agent": dict(agent, agent_status="done", state_change_seq=4)}),
                _json_proc({"agent": dict(agent, agent_status="done", state_change_seq=4)}),
            ]
        )
        transport = HerdrTransport(
            "example",
            self.workspace,
            environ={"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "w1"},
            runner=runner,
            sleeper=lambda _: None,
            settled_confirmation_polls=1,
            inspect_runtime_errors=False,
        )
        outcome = transport.dispatch(Harness.CODEX, "inspect", timeout_seconds=10)
        self.assertEqual(outcome.state, AgentState.DONE)
        self.assertEqual(len(runner.calls), 5)

    def test_post_settlement_transport_failure_enters_attention_not_requeue(self) -> None:
        agent = {
            "agent": "codex",
            "agent_status": "idle",
            "cwd": str(self.workspace),
            "foreground_cwd": str(self.workspace),
            "interactive_ready": True,
            "pane_id": "w1:p9",
            "tab_id": "w1:t1",
            "state_change_seq": 1,
        }
        runner = _ScriptedRunner(
            [
                _json_proc({"agent": agent}),
                _json_proc({"ok": True}),
                _json_proc({"agent": agent}),
                _json_proc({"agent": dict(agent, agent_status="done", state_change_seq=2)}),
                _err_proc("herdr_timeout"),
            ]
        )
        store = Store(self.workspace / "state.db")
        store.initialize()
        store.enqueue(_job("post-settle", max_attempts=3))
        claimed = store.claim("example", limit=1, lease_seconds=60)[0]
        transport = HerdrTransport(
            "example",
            self.workspace,
            environ={"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "w1"},
            runner=runner,
            sleeper=lambda _: None,
            settled_confirmation_polls=0,
            inspect_runtime_errors=True,
        )
        outcome = transport.dispatch(
            Harness.CODEX,
            "inspect",
            timeout_seconds=10,
            agent_name=claimed.agent_name,
            context=DispatchContext(
                PlacementTarget.TAB,
                "post-settle",
                "post-settle",
                attempt_progress=lambda p: store.record_attempt_progress(claimed, p),
            ),
        )
        self.assertFalse(outcome.agent_settled)
        state = store.record_outcome(claimed, outcome)
        self.assertEqual(state, JobState.BLOCKED)
        self.assertEqual(store.attempt_phase(claimed.attempt_id), AttemptPhase.ATTENTION)

    def test_batch_pane_close_preserves_siblings_and_worktree_error_returns_outcome(self) -> None:
        runner = _ScriptedRunner(
            [
                _json_proc(
                    {
                        "root_pane": {"pane_id": "w1:p1"},
                        "tab": {"tab_id": "w1:t1"},
                        "workspace": {"workspace_id": "w1"},
                    }
                ),
                _json_proc(
                    {
                        "layout": {
                            "workspace_id": "w1",
                            "tab_id": "w1:t1",
                            "panes": [
                                {"pane_id": "w1:p1", "rect": {"width": 100, "height": 40}},
                            ],
                        }
                    }
                ),
                _json_proc({"pane": {"pane_id": "w1:p2"}}),
                _json_proc({"ok": True}),
                _json_proc({"ok": True}),
            ]
        )
        layout = HerdrLayout("example", self.workspace, "w1", runner)
        t1 = layout.provision(DispatchContext(PlacementTarget.PANE, "one", "k1", batch_key="b1"))
        t2 = layout.provision(DispatchContext(PlacementTarget.PANE, "two", "k2", batch_key="b1"))
        layout.close_temporary(t1)
        self.assertEqual(runner.calls[-1], ["herdr", "pane", "close", "w1:p1"])
        layout.close_temporary(t2)
        self.assertEqual(runner.calls[-1], ["herdr", "tab", "close", "w1:t1"])

        transport = HerdrTransport(
            "example",
            self.workspace,
            environ={"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "w1"},
            runner=_ScriptedRunner([]),
        )
        outcome = transport.dispatch(
            Harness.CODEX,
            "work",
            timeout_seconds=10,
            context=DispatchContext(PlacementTarget.WORKTREE, "wt", "wt-1", worktree_root=None),
        )
        self.assertEqual(outcome.error_code, "placement_worktree_root_missing")
        self.assertIsNone(outcome.execution_path)


class CoordinatorHealthAndDeliveryStateMachineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def test_empty_queue_planner_refreshes_health_and_deadline_skips_claim(self) -> None:
        base = load_workflow(REPO_ROOT / "workflows/multi-harness.toml")
        planner_prompt = self.root / "planner.md"
        planner_prompt.write_text("Plan tasks.", encoding="utf-8")
        config = replace(
            base,
            workspace=self.root,
            state_db=self.root / "state.db",
            planner=replace(
                base.planner,
                enabled=True,
                prompt_file=planner_prompt,
                output_file=self.root / "plan.json",
            ),
        )
        store = Store(config.state_db)
        store.initialize()
        probed: list[Harness] = []

        def probe(_workflow: object, harness: Harness, _timeout: int) -> dict[str, object]:
            probed.append(harness)
            return {"status": "ready"}

        class EmptyPlannerDispatcher:
            def dispatch(self, harness: Harness, prompt: str, **kwargs: object) -> DispatchOutcome:
                del harness, prompt, kwargs
                config.planner.output_file.write_text('{"tasks": []}', encoding="utf-8")
                return DispatchOutcome("ctrl", AgentState.DONE, False, "w1:p1", agent_settled=True)

            def respond(self, *args: object, **kwargs: object) -> DispatchOutcome:
                raise AssertionError("unused")

        health = HarnessHealth(store, config, probe=probe, allow_live_probe=True)
        coordinator = Coordinator(
            config,
            store=store,
            dispatcher=EmptyPlannerDispatcher(),
            health=health,
            readiness_probe=probe,
            worker_harnesses=(Harness.CODEX,),
            controller_harness=Harness.CODEX,
        )
        coordinator.run_once()
        self.assertEqual(probed, [Harness.CODEX])

        store.enqueue(
            NewJob(
                workflow=config.name,
                workspace=str(self.root),
                title="t",
                harness=Harness.CODEX,
                prompt="work",
                dedupe_key="deadline-no-claim",
                max_attempts=1,
                placement=PlacementTarget.TAB,
            )
        )
        result = coordinator.run_until_idle(timeout_seconds=1)
        self.assertTrue(result["idle"] or result["reason"] == "drain_timeout")
        store.enqueue(
            NewJob(
                workflow=config.name,
                workspace=str(self.root),
                title="t2",
                harness=Harness.CODEX,
                prompt="work",
                dedupe_key="expired-before-claim",
                max_attempts=1,
                placement=PlacementTarget.TAB,
            )
        )
        with self.assertRaises(_DispatchDeadlineExceeded):
            coordinator.run_once(dispatch_deadline=time.monotonic() - 1.0)
        job_row = next(
            row for row in store.jobs(config.name) if row["dedupe_key"] == "expired-before-claim"
        )
        self.assertEqual(job_row["attempts"], 0)
        self.assertEqual(job_row["state"], JobState.PENDING.value)

    def test_health_probe_deadline_clamping_cached_ready_and_task_receipt_too_large(self) -> None:
        base = load_workflow(REPO_ROOT / "workflows/multi-harness.toml")
        config = replace(base, workspace=self.root, state_db=self.root / "state.db")
        store = Store(config.state_db)
        store.initialize()
        health = HarnessHealth(
            store,
            config,
            allow_live_probe=True,
            isolate_probes=False,
            probe_timeout_seconds=5,
        )
        # Nearly exhausted deadline must not poison durable health state.
        res = health.run_probe(
            Harness.CODEX,
            lambda _w, _h, _t: {"status": "ready"},
            deadline=time.monotonic() + 0.05,
        )
        self.assertEqual(res["error_code"], "timeout")
        row = store.harness_health_rows(config.name, str(self.root))
        self.assertEqual(row[0]["status"], "unknown")

        health.record_probe(Harness.CODEX, {"status": "ready"})
        cached = health.run_probe(
            Harness.CODEX,
            lambda _w, _h, _t: {"status": "error", "error_code": "unexpected"},
            force=False,
        )
        self.assertEqual(cached, {"status": "ready", "error_code": None})

        updated = health.record_dispatch(
            Harness.CODEX,
            DispatchOutcome(
                "ho-codex",
                AgentState.IDLE,
                False,
                "w1:p2",
                "task_receipt_too_large",
                agent_settled=True,
            ),
        )
        assert updated is not None
        self.assertEqual(updated.status, HarnessHealthStatus.READY)

        invalid = health.record_dispatch(
            Harness.CODEX,
            DispatchOutcome(
                "ho-codex",
                AgentState.IDLE,
                False,
                "w1:p2",
                "BAD CODE!",
                agent_settled=True,
            ),
        )
        assert invalid is not None
        self.assertEqual(invalid.status, HarnessHealthStatus.DEGRADED)
        self.assertEqual(invalid.reason, "readiness_reason_invalid")

    def test_auto_controller_intersects_candidates_and_fifo_outputs_fail_nonblocking(self) -> None:
        base = load_workflow(REPO_ROOT / "workflows/multi-harness.toml")
        config = replace(base, workspace=self.root, state_db=self.root / "state.db")
        store = Store(config.state_db)
        store.initialize()
        health = HarnessHealth(store, config, allow_live_probe=False)
        health.record_probe(Harness.DROID, {"status": "ready"})
        health.record_probe(Harness.CODEX, {"status": "ready"})
        snapshot = health.snapshot((Harness.DROID, Harness.CODEX), refresh=False)
        selected = select_controller_harness(
            config,
            worker_harnesses=(Harness.CODEX,),
            force_auto=True,
            health=health,
            health_snapshot=snapshot,
        )
        self.assertEqual(selected, Harness.CODEX)

        topo_fifo = self.root / "topology.fifo"
        plan_fifo = self.root / "planner.fifo"
        os.mkfifo(topo_fifo)
        os.mkfifo(plan_fifo)
        errors: list[Exception] = []

        def read_fifos() -> None:
            try:
                with self.assertRaisesRegex(TopologyDecisionError, "topology_output_unreadable"):
                    load_topology_decision(topo_fifo, supports_worktree=True)
                with self.assertRaisesRegex(PlannerOutputError, "planner_output_unreadable"):
                    load_planner_tasks(plan_fifo, max_tasks=5)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=read_fifos, daemon=True)
        worker.start()
        worker.join(timeout=2.0)
        self.assertFalse(worker.is_alive(), "FIFO read blocked instead of failing fast")
        self.assertEqual(errors, [])

    def test_probe_harness_readiness_and_dashboard_resume_lease_projections(self) -> None:
        base = load_workflow(REPO_ROOT / "workflows/multi-harness.toml")
        config = replace(base, workspace=self.root, state_db=self.root / "state.db")

        class FatalReceiptTransport:
            def dispatch(self, *_args: object, **_kwargs: object) -> DispatchOutcome:
                return DispatchOutcome(
                    "doctor",
                    AgentState.DONE,
                    False,
                    "w1:p2",
                    error_code="agent_auth_failed",
                    task_verified=True,
                    agent_settled=True,
                )

            def close_created_agent(self, _name: str) -> None:
                return None

        readiness = probe_harness_readiness(
            config,
            Harness.CODEX,
            10,
            transport=FatalReceiptTransport(),  # type: ignore[arg-type]
        )
        self.assertEqual(readiness["status"], "auth_required")

        now = 2_000.0
        jobs = (
            {
                "id": 1,
                "title": "Active resume",
                "harness": "codex",
                "dedupe_key": "r1",
                "placement": "tab",
                "state": "blocked",
                "attempts": 1,
                "max_attempts": 2,
                "available_at": now - 10,
                "lease_until": now + 60,
                "agent_name": "ho-codex",
                "error_code": "agent_blocked",
                "error_summary": None,
                "correlation_id": "c1",
                "agent_settled": False,
                "task_verified": None,
                "receipt_kind": None,
                "execution_path": "/repo",
                "herdr_workspace_id": "w1",
                "created_at": now - 20,
                "updated_at": now - 5,
            },
            {
                "id": 2,
                "title": "Expired resume",
                "harness": "codex",
                "dedupe_key": "r2",
                "placement": "tab",
                "state": "blocked",
                "attempts": 1,
                "max_attempts": 2,
                "available_at": now - 10,
                "lease_until": now - 1,
                "agent_name": "ho-codex-2",
                "error_code": "agent_blocked",
                "error_summary": None,
                "correlation_id": "c2",
                "agent_settled": False,
                "task_verified": None,
                "receipt_kind": None,
                "execution_path": "/repo",
                "herdr_workspace_id": "w1",
                "created_at": now - 20,
                "updated_at": now - 5,
            },
        )
        herdr = HerdrObservation(
            "ok",
            None,
            (),
            (),
            (),
            (
                {
                    "name": "ho-codex",
                    "agent": "codex",
                    "agent_status": "working",
                    "workspace_id": "w1",
                },
            ),
            (),
        )

        class _StaticQueue:
            def observe(self) -> QueueObservation:
                return QueueObservation(jobs, ())

        class _StaticHerdr:
            def observe(self) -> HerdrObservation:
                return herdr

        snapshot = RuntimeProjector(
            "example",
            _StaticQueue(),  # type: ignore[arg-type]
            _StaticHerdr(),  # type: ignore[arg-type]
            clock=lambda: now,
        ).snapshot()
        projected = snapshot["jobs"]
        assert isinstance(projected, list)
        self.assertNotIn("terminal_job_agent_working", projected[0]["drift"])
        self.assertIn("lease_expired", projected[1]["drift"])

    def test_wayfinder_keeps_initial_map_immutable_and_proxy_succeeds_on_round_8(self) -> None:
        base = load_workflow(REPO_ROOT / "workflows/multi-harness.toml")
        delivery_config = replace(
            base.standardized_delivery,
            artifact_root=self.root / "deliveries",
            tracker_root=self.root / "tracker",
            wayfinder=WayfinderMode.ALWAYS,
        )
        config = replace(base, workspace=self.root, standardized_delivery=delivery_config)

        class WayfinderStub:
            def dispatch(
                self,
                _ws: Path,
                _harness: Harness,
                prompt: str,
                *,
                timeout_seconds: int,
                agent_name: str,
            ) -> DispatchOutcome:
                del timeout_seconds
                path = Path(prompt.splitlines()[-4].strip())
                if not str(path).endswith(".json"):
                    for line in prompt.splitlines():
                        if line.strip().endswith(".json"):
                            path = Path(line.strip())
                            break
                if "Chart a Wayfinder decision map" in prompt:
                    payload: dict[str, object] = {
                        "destination": "Goal",
                        "notes": ["Note"],
                        "decisions": [
                            {
                                "id": "01",
                                "title": "Choice",
                                "question": "A or B?",
                                "kind": "research",
                                "blocked_by": [],
                                "resolution": "",
                            }
                        ],
                        "not_yet_specified": ["Choice"],
                        "out_of_scope": ["None"],
                    }
                else:
                    payload = {
                        "ticket_id": "01",
                        "resolution": "Use A.",
                        "new_decisions": [],
                        "not_yet_specified": [],
                        "out_of_scope": ["None"],
                    }
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(payload), encoding="utf-8")
                return DispatchOutcome(agent_name, AgentState.DONE, False, "w1:p1")

            def read_agent(self, _ws: Path, _name: str, *, lines: int = 120) -> str:
                del lines
                return ""

            def respond(self, *_args: object, **_kwargs: object) -> DispatchOutcome:
                raise AssertionError("unused")

        delivery = StandardizedDelivery(
            config,
            dispatcher=WayfinderStub(),
            tracker=LocalMarkdownTracker(delivery_config.tracker_root),
            controller_harness=Harness.DROID,
            worker_harnesses=(Harness.DROID,),
        )
        delivery._goal = "Goal"
        delivery._run_root = delivery_config.artifact_root / "wf-immutable"
        delivery._run_root.mkdir(parents=True)
        resolved_map = delivery._run_wayfinder()
        assert resolved_map is not None
        initial_on_disk = json.loads((delivery._run_root / "wayfinder-map.json").read_text())
        self.assertEqual(initial_on_disk["decisions"][0]["resolution"], "")
        self.assertTrue((delivery._run_root / "wayfinder-map-resolved.json").is_file())

        class EighthRoundDispatcher:
            def __init__(self) -> None:
                self.responses = 0

            def dispatch(
                self,
                _ws: Path,
                _harness: Harness,
                prompt: str,
                *,
                timeout_seconds: int,
                agent_name: str,
            ) -> DispatchOutcome:
                del timeout_seconds
                if "principal proxy" in prompt.lower():
                    for line in prompt.splitlines():
                        if line.strip().endswith(".json"):
                            out = Path(line.strip())
                            out.parent.mkdir(parents=True, exist_ok=True)
                            out.write_text(
                                json.dumps(
                                    {
                                        "action": "answer",
                                        "category": "spec-authorized",
                                        "response": f"answer-{self.responses + 1}",
                                        "rationale": "ok",
                                    }
                                ),
                                encoding="utf-8",
                            )
                            break
                    return DispatchOutcome(agent_name, AgentState.DONE, False, "w1:p3")
                return DispatchOutcome(
                    agent_name, AgentState.BLOCKED, False, "w1:p2", "agent_blocked"
                )

            def read_agent(self, _ws: Path, _name: str, *, lines: int = 120) -> str:
                del lines
                return f"Question #{self.responses + 1}"

            def respond(
                self,
                _ws: Path,
                name: str,
                _harness: Harness,
                _response: str,
                *,
                timeout_seconds: int,
            ) -> DispatchOutcome:
                del timeout_seconds
                self.responses += 1
                state = (
                    AgentState.DONE if self.responses == MAX_PROXY_ROUNDS else AgentState.BLOCKED
                )
                return DispatchOutcome(name, state, True, "w1:p2")

        proxy_delivery = StandardizedDelivery(
            config,
            dispatcher=EighthRoundDispatcher(),
            tracker=LocalMarkdownTracker(delivery_config.tracker_root),
            controller_harness=Harness.DROID,
            worker_harnesses=(Harness.DROID,),
        )
        proxy_delivery._goal = "Goal"
        proxy_delivery._run_root = delivery_config.artifact_root / "proxy-8"
        proxy_delivery._run_root.mkdir(parents=True)
        outcome = proxy_delivery._dispatch_with_proxy(self.root, Harness.DROID, "work", role="t1")
        self.assertEqual(outcome.state, AgentState.DONE)

    def test_github_tracker_dependent_close_open_completed_and_git_merge_abort(self) -> None:
        plan = DeliveryPlan(
            slug="demo",
            title="Demo",
            problem_statement="Problem",
            solution="Solution",
            user_stories=("Story",),
            implementation_decisions=("Decision",),
            testing_decisions=("Test",),
            out_of_scope=("None",),
            further_notes=("Note",),
            seams=("Seam",),
            tickets=(
                DeliveryTicket("01", "First", "Goal 1", (), ("AC 1",)),
                DeliveryTicket("02", "Second", "Goal 2", ("01",), ("AC 2",)),
            ),
        )
        markers = tracker_markers("a" * 12, plan, nonce="b" * 32)
        issues: dict[str, dict[str, object]] = {}

        def fake_gh(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if argv[:3] == ["gh", "issue", "create"]:
                num = str(len(issues) + 1)
                url = f"https://github.com/owner/repo/issues/{num}"
                title = argv[argv.index("--title") + 1]
                body = Path(argv[argv.index("--body-file") + 1]).read_text(encoding="utf-8")
                issues[num] = {
                    "number": int(num),
                    "url": url,
                    "title": title,
                    "body": body,
                    "state": "OPEN",
                }
                return subprocess.CompletedProcess(argv, 0, f"{url}\n", "")
            if argv[:3] == ["gh", "issue", "list"]:
                raw_search = argv[argv.index("--search") + 1]
                search = raw_search.split('"')[1] if '"' in raw_search else raw_search
                matched = [item for item in issues.values() if search in str(item["body"])]
                return subprocess.CompletedProcess(argv, 0, json.dumps(matched), "")
            if argv[:3] == ["gh", "issue", "view"]:
                num = argv[3]
                return subprocess.CompletedProcess(argv, 0, json.dumps(issues[num]), "")
            if argv[:3] == ["gh", "issue", "edit"]:
                num = argv[3]
                body = Path(argv[argv.index("--body-file") + 1]).read_text(encoding="utf-8")
                issues[num]["body"] = body
                return subprocess.CompletedProcess(argv, 0, "", "")
            if argv[:3] == ["gh", "issue", "close"]:
                num = argv[3]
                issues[num]["state"] = "CLOSED"
                return subprocess.CompletedProcess(argv, 0, "", "")
            raise AssertionError(f"unexpected gh call: {argv}")

        tracker = GithubTracker("owner/repo", runner=fake_gh)
        tracker.publish(plan, markers=markers)
        receipt2 = TicketReceipt(
            "02",
            "a" * 40,
            (AcceptanceResult("AC 2", True, "Verified"),),
            ("pytest",),
            "Done 2",
        )
        self.assertFalse(
            tracker.observe_close(plan.tickets[1], receipt2, marker=markers.ticket("02"))
        )
        tracker.close(plan.tickets[1], receipt2, marker=markers.ticket("02"))
        self.assertEqual(issues["3"]["state"], "CLOSED")
        # Simulate crash between edit and close: body is completed while state is still OPEN.
        issues["3"]["state"] = "OPEN"
        observed = tracker.observe_publication(plan, markers=markers, receipts={"02": receipt2})
        self.assertIsNotNone(observed)

        repo = self.root / "repo"
        repo.mkdir()
        for cmd in (
            ["git", "init", "-b", "main"],
            ["git", "config", "user.email", "test@example.com"],
            ["git", "config", "user.name", "Test"],
        ):
            subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
        (repo / "conflict.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "conflict.txt"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)
        gw = GitWorkspace(repo, self.root / "rt", "demo")
        base_commit = gw.base_commit()
        integration = gw.create_integration(base_commit=base_commit)
        t1 = gw.create_ticket("01", base_commit=base_commit)
        t2 = gw.create_ticket("02", base_commit=base_commit)
        (t1.path / "conflict.txt").write_text("from-t1\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-am", "t1"], cwd=t1.path, check=True, capture_output=True)
        (t2.path / "conflict.txt").write_text("from-t2\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-am", "t2"], cwd=t2.path, check=True, capture_output=True)
        gw.merge(integration, t1)
        with self.assertRaisesRegex(GitWorkspaceError, "ticket_merge_failed"):
            gw.merge(integration, t2)
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=integration.path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(status, "")


if __name__ == "__main__":
    unittest.main()
