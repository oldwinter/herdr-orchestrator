"""Two-way mutation-hardening tests for lease, retry, dedup, receipt, and fencing invariants."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from herdr_orchestrator.attempts import StoreError
from herdr_orchestrator.completion import (
    MAX_COMPLETION_OUTPUT_BYTES,
    MAX_FILE_RECEIPT_BYTES,
    STRUCTURED_COMPLETION_MARKER,
    CompletionIdentity,
    CompletionPolicy,
    CompletionResult,
    CompletionStatus,
    VerificationClass,
    file_receipt_snapshot,
    parse_structured_completion,
)
from herdr_orchestrator.model import (
    AgentState,
    AttemptPhase,
    AttemptProgress,
    DispatchOutcome,
    Harness,
    JobState,
    NewJob,
    PlacementTarget,
)
from herdr_orchestrator.store import Store
from herdr_orchestrator.supervision import Supervision


def _job(
    key: str,
    *,
    workspace: str = "/workspace",
    harness: Harness = Harness.CODEX,
    max_attempts: int = 2,
    completion_policy: CompletionPolicy | None = None,
    depends_on: tuple[int, ...] = (),
) -> NewJob:
    return NewJob(
        workflow="example",
        workspace=workspace,
        title=f"Job {key}",
        harness=harness,
        prompt=f"Prompt for {key}",
        dedupe_key=key,
        max_attempts=max_attempts,
        placement=PlacementTarget.TAB,
        completion_policy=completion_policy,
        depends_on=depends_on,
    )


class MutationHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.store = Store(self.root / "state.db")
        self.store.initialize()

    def test_m01_exact_lease_expiry_boundary_is_reclaimable(self) -> None:
        with patch("herdr_orchestrator.store.time.time", return_value=100.0):
            self.store.enqueue(_job("lease-boundary"))
            first = self.store.claim("example", limit=1, lease_seconds=30)[0]
        self.assertEqual(first.lease_until, 130.0)
        with patch("herdr_orchestrator.store.time.time", return_value=129.999):
            self.assertEqual(self.store.claim("example", limit=1, lease_seconds=30), [])
        with patch("herdr_orchestrator.store.time.time", return_value=130.0):
            reclaimed = self.store.claim("example", limit=1, lease_seconds=30)
        self.assertEqual(len(reclaimed), 1)
        self.assertTrue(reclaimed[0].recovery)
        self.assertEqual(reclaimed[0].attempt_id, first.attempt_id)

    def test_m02_retry_failed_enforces_workspace_isolation(self) -> None:
        job_id, _ = self.store.enqueue(_job("ws-a-job", workspace="/ws-a", max_attempts=1))
        claimed = self.store.claim("example", limit=1, lease_seconds=60, workspace="/ws-a")[0]
        self.store.record_outcome(
            claimed,
            DispatchOutcome(claimed.agent_name, AgentState.UNKNOWN, False, "p1", "herdr_timeout"),
        )
        with self.assertRaisesRegex(StoreError, "job_not_found"):
            self.store.retry_failed("example", job_id, extra_attempts=1, workspace="/ws-b")
        retried = self.store.retry_failed("example", job_id, extra_attempts=1, workspace="/ws-a")
        self.assertEqual(retried["state"], JobState.PENDING.value)

    def test_m03_enqueue_rejects_changed_completion_policy_on_same_dedupe_key(self) -> None:
        self.store.enqueue(
            _job("policy-dedupe", completion_policy=CompletionPolicy.LEGACY_UNVERIFIED)
        )
        with self.assertRaisesRegex(StoreError, "dedupe_contract_conflict"):
            self.store.enqueue(
                _job("policy-dedupe", completion_policy=CompletionPolicy.STRUCTURED_V2)
            )

    def test_m04_retry_failed_rejects_blocked_and_succeeded_jobs(self) -> None:
        blocked_id, _ = self.store.enqueue(_job("blocked-job", max_attempts=1))
        claimed = self.store.claim("example", limit=1, lease_seconds=60)[0]
        self.store.record_outcome(
            claimed,
            DispatchOutcome(claimed.agent_name, AgentState.BLOCKED, False, "p1", "agent_blocked"),
        )
        with self.assertRaisesRegex(StoreError, "job_not_retryable"):
            self.store.retry_failed("example", blocked_id, extra_attempts=1)

        ok_id, _ = self.store.enqueue(_job("ok-job", harness=Harness.DROID, max_attempts=1))
        claimed_ok = self.store.claim("example", limit=1, lease_seconds=60)[0]
        self.store.record_outcome(
            claimed_ok,
            DispatchOutcome(claimed_ok.agent_name, AgentState.DONE, False, "p2"),
        )
        with self.assertRaisesRegex(StoreError, "job_not_retryable"):
            self.store.retry_failed("example", ok_id, extra_attempts=1)

    def test_m05_verified_failed_or_blocked_parent_never_unblocks_dag_child(self) -> None:
        parent_id, _ = self.store.enqueue(
            _job(
                "verified-failed-parent",
                max_attempts=1,
                completion_policy=CompletionPolicy.STRUCTURED_V2,
            )
        )
        child_id, _ = self.store.enqueue(
            _job("dag-child", harness=Harness.DROID, depends_on=(parent_id,))
        )
        parent = self.store.claim("example", limit=10, lease_seconds=60)[0]
        self.assertEqual(parent.job_id, parent_id)
        verified_failure = CompletionResult(
            CompletionPolicy.STRUCTURED_V2,
            VerificationClass.VERIFIED,
            CompletionStatus.FAILED,
            "Build failed with exit code 1",
            None,
        )
        state = self.store.record_outcome(
            parent,
            DispatchOutcome(
                parent.agent_name,
                AgentState.DONE,
                False,
                "p1",
                agent_settled=True,
                task_verified=True,
                completion=verified_failure,
            ),
        )
        self.assertEqual(state, JobState.FAILED)
        parent_row = next(row for row in self.store.jobs("example") if row["id"] == parent_id)
        self.assertIs(parent_row["task_verified"], True)
        # Child must remain blocked because parent.state != 'succeeded', even with task_verified=1.
        self.assertEqual(self.store.claim("example", limit=10, lease_seconds=60), [])
        child_row = next(row for row in self.store.jobs("example") if row["id"] == child_id)
        self.assertEqual(child_row["attempts"], 0)

    def test_m06_claim_with_fresh_health_rejects_ready_row_with_active_cooldown(self) -> None:
        with patch("herdr_orchestrator.store.time.time", return_value=100.0):
            self.store.enqueue(_job("cooldown-job", workspace="/ws"))
        self.store.upsert_harness_health(
            workflow="example",
            workspace="/ws",
            harness=Harness.CODEX,
            status="ready",
            reason="readiness_ready",
            source="doctor",
            observed_at=100.0,
            expires_at=200.0,
            cooldown_until=150.0,
            retryable_failures=0,
        )
        with patch("herdr_orchestrator.store.time.time", return_value=120.0):
            blocked = self.store.claim(
                "example",
                limit=1,
                lease_seconds=60,
                workspace="/ws",
                require_fresh_health=True,
            )
        self.assertEqual(blocked, [])
        with patch("herdr_orchestrator.store.time.time", return_value=150.0):
            allowed = self.store.claim(
                "example",
                limit=1,
                lease_seconds=60,
                workspace="/ws",
                require_fresh_health=True,
            )
        self.assertEqual(len(allowed), 1)

    def test_m07_attempt_progress_rejects_backward_phase_regression(self) -> None:
        self.store.enqueue(_job("monotonic-phase"))
        claimed = self.store.claim("example", limit=1, lease_seconds=60)[0]
        self.store.record_attempt_progress(
            claimed,
            AttemptProgress(AttemptPhase.RUNTIME_ACQUIRED, claimed.agent_name, pane_id="p1"),
        )
        self.store.record_attempt_progress(
            claimed,
            AttemptProgress(AttemptPhase.PROMPT_ACCEPTED, claimed.agent_name, pane_id="p1"),
        )
        self.store.record_attempt_progress(
            claimed,
            AttemptProgress(
                AttemptPhase.SETTLED,
                claimed.agent_name,
                pane_id="p1",
                agent_state=AgentState.DONE,
                agent_settled=True,
            ),
        )
        with self.assertRaisesRegex(StoreError, "attempt_phase_invalid"):
            self.store.record_attempt_progress(
                claimed,
                AttemptProgress(AttemptPhase.RUNTIME_ACQUIRED, claimed.agent_name, pane_id="p1"),
            )

    def test_m08_isolated_fencing_token_mismatch_rejects_progress_and_outcome(self) -> None:
        self.store.enqueue(_job("fence-isolation"))
        claimed = self.store.claim("example", limit=1, lease_seconds=60)[0]
        wrong_fence = replace(claimed, fencing_token="wrong-fencing-token")
        with self.assertRaisesRegex(StoreError, "job_lease_lost"):
            self.store.record_attempt_progress(
                wrong_fence,
                AttemptProgress(AttemptPhase.RUNTIME_ACQUIRED, claimed.agent_name, pane_id="p1"),
            )
        with self.assertRaisesRegex(StoreError, "job_lease_lost"):
            self.store.record_outcome(
                wrong_fence,
                DispatchOutcome(claimed.agent_name, AgentState.DONE, False, "p1"),
            )
        self.assertEqual(self.store.attempt_phase(claimed.attempt_id), AttemptPhase.CLAIMED)

    def test_m09_file_receipt_exact_max_bytes_boundary_is_accepted(self) -> None:
        exact_file = self.root / "exact-max.bin"
        exact_file.write_bytes(b"x" * MAX_FILE_RECEIPT_BYTES)
        snapshot = file_receipt_snapshot(exact_file)
        self.assertTrue(snapshot.exists)
        self.assertEqual(snapshot.size, MAX_FILE_RECEIPT_BYTES)

    def test_m10_structured_completion_exact_max_output_bytes_boundary_is_accepted(self) -> None:
        identity = CompletionIdentity(job_id=7, attempt=1, fencing_token="tok-7")
        envelope = STRUCTURED_COMPLETION_MARKER + json.dumps(
            {
                "schema_version": 2,
                "job_id": 7,
                "attempt": 1,
                "fencing_token": "tok-7",
                "status": "completed",
                "evidence_summary": "exact boundary",
            },
            separators=(",", ":"),
        )
        pad_len = MAX_COMPLETION_OUTPUT_BYTES - len(envelope.encode("utf-8")) - 1
        output_after = ("a" * pad_len) + "\n" + envelope
        self.assertEqual(len(output_after.encode("utf-8")), MAX_COMPLETION_OUTPUT_BYTES)
        result = parse_structured_completion("", output_after, identity)
        self.assertEqual(result.verification, VerificationClass.VERIFIED)
        self.assertEqual(result.status, CompletionStatus.COMPLETED)

    def test_m11_supervision_dispatch_mail_rejects_recently_expired_positive_lease(self) -> None:
        self.store.enqueue(_job("mail-lease"))
        claimed = self.store.claim("example", limit=1, lease_seconds=60)[0]
        mail = Supervision(self.store.path, "example", "/workspace")
        recently_expired = time.time() - 1.0
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute(
                "UPDATE job_attempts SET lease_until = ? WHERE id = ?",
                (recently_expired, claimed.attempt_id),
            )
        with self.assertRaisesRegex(StoreError, "supervision_stale_dispatch"):
            mail.send(
                sender=claimed.agent_name,
                recipient="coordinator",
                body="still alive",
                dedupe_key="hb-1",
                kind="heartbeat",
                job_id=claimed.job_id,
                attempt_id=claimed.attempt_id,
                fencing_token=claimed.fencing_token,
            )

    def test_m12_supervision_mail_dedupe_rejects_subject_priority_and_kind_drift(self) -> None:
        mail = Supervision(self.store.path, "example", "/workspace")
        mail.send(
            sender="coord",
            recipient="worker-1",
            body="same body",
            dedupe_key="msg-1",
            kind="status",
            subject="Original subject",
            priority="normal",
        )
        for changes in (
            {"subject": "Altered subject"},
            {"priority": "urgent"},
            {"kind": "handoff"},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(StoreError, "supervision_dedupe_conflict"),
            ):
                mail.send(
                    sender="coord",
                    recipient="worker-1",
                    body="same body",
                    dedupe_key="msg-1",
                    kind=changes.get("kind", "status"),
                    subject=changes.get("subject", "Original subject"),
                    priority=changes.get("priority", "normal"),
                )


if __name__ == "__main__":
    unittest.main()
