"""Durable guardrails for recurring bugs from git history.

Each guardrail targets a real bug class fixed in this repository's history:
- G1 (77e8110): Non-blocking os.open() to reject FIFO files without hanging.
- G2 (fb9e7d2): Forbid os.fork() / fork multiprocessing contexts in src/.
- G3 (0d666f5): Reject NaN/Inf/bool floats in SQLite metadata & planner intervals.
- G4 (f48527c): Preserve blocked slot ownership and prioritize expired running recovery.
- G5 (bf36d46): Classify generic HTTP 401/403 status-code provider errors as auth failures.
"""

from __future__ import annotations

import ast
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import herdr_orchestrator
from herdr_orchestrator.herdr import AUTH_FAILURE
from herdr_orchestrator.model import (
    AgentState,
    DispatchOutcome,
    Harness,
    NewJob,
    PlacementTarget,
)
from herdr_orchestrator.store import Store, StoreError


def _package_root() -> Path:
    package_file = herdr_orchestrator.__file__
    assert package_file is not None
    return Path(package_file).resolve().parent


def _function_has_flag(node: ast.AST, flag_names: set[str]) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Attribute) and child.attr in flag_names:
            return True
        if (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "getattr"
            and len(child.args) >= 2
            and isinstance(child.args[1], ast.Constant)
            and child.args[1].value in flag_names
        ):
            return True
    return False


def _is_os_attr_call(node: ast.Call, attr: str) -> bool:
    return (
        isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "os"
        and node.func.attr == attr
    )


class HistoricalBugGuardrailTests(unittest.TestCase):
    def test_g1_all_source_os_open_calls_are_nonblocking_or_directory_only(self) -> None:
        """Guardrail for 77e8110: prevent FIFO blocking in any os.open() call under src/."""
        package_root = _package_root()
        violations: list[str] = []
        for path in sorted(package_root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for func in ast.walk(tree):
                if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                open_calls = [
                    node
                    for node in ast.walk(func)
                    if isinstance(node, ast.Call) and _is_os_attr_call(node, "open")
                ]
                if not open_calls:
                    continue
                if not _function_has_flag(func, {"O_NONBLOCK", "O_DIRECTORY"}):
                    rel = path.relative_to(package_root)
                    for call in open_calls:
                        violations.append(f"{rel}:{call.lineno} ({func.name})")
        self.assertEqual(
            violations,
            [],
            f"os.open() calls missing O_NONBLOCK/O_DIRECTORY guard: {violations}",
        )

    def test_g2_source_forbids_os_fork_and_fork_multiprocessing_contexts(self) -> None:
        """Guardrail for fb9e7d2: prevent os.fork() deadlocks in multithreaded orchestration."""
        package_root = _package_root()
        violations: list[str] = []
        for path in sorted(package_root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            rel = path.relative_to(package_root)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and _is_os_attr_call(node, "fork"):
                    violations.append(f"{rel}:{node.lineno} os.fork()")
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get_context"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value in {"fork", "forkserver"}
                ):
                    violations.append(f"{rel}:{node.lineno} get_context({node.args[0].value!r})")
        self.assertEqual(
            violations,
            [],
            f"Forbidden fork usage in multithreaded source: {violations}",
        )

    def test_g3_metadata_and_planner_intervals_reject_non_finite_and_bool_floats(self) -> None:
        """Guardrail for 0d666f5: reject NaN/Inf/bool values in metadata float boundaries."""
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "state.db")
            store.initialize()
            for invalid in (float("nan"), float("inf"), float("-inf"), True, False):
                with (
                    self.subTest(value=invalid),
                    self.assertRaisesRegex(StoreError, "metadata_invalid_float"),
                ):
                    store.set_metadata_float("k", invalid)
                with (
                    self.subTest(reserve_value=invalid),
                    self.assertRaisesRegex(StoreError, "metadata_invalid_float"),
                ):
                    store.reserve_planner_run("wf", 60, now=invalid)

    def test_g4_blocked_slot_stays_reserved_and_expired_running_recovers_first(self) -> None:
        """Guardrail for f48527c: blocked slots stay reserved and expired running recovers first."""
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "state.db")
            store.initialize()
            with patch("herdr_orchestrator.store.time.time", return_value=100.0):
                store.enqueue(
                    NewJob(
                        workflow="example",
                        title="Blocked slot holder",
                        harness=Harness.CODEX,
                        prompt="work 1",
                        dedupe_key="blocked-1",
                        max_attempts=2,
                        placement=PlacementTarget.TAB,
                    )
                )
                first = store.claim(
                    "example",
                    limit=1,
                    lease_seconds=30,
                    slot_names={"codex:tab": ("slot-1",)},
                    slot_limits={"codex": 1},
                )[0]
                store.record_outcome(
                    first,
                    DispatchOutcome(
                        first.agent_name, AgentState.BLOCKED, False, "p1", "agent_blocked"
                    ),
                )
                store.enqueue(
                    NewJob(
                        workflow="example",
                        title="Queued behind blocked",
                        harness=Harness.CODEX,
                        prompt="work 2",
                        dedupe_key="queued-2",
                        max_attempts=2,
                        placement=PlacementTarget.PANE,
                    )
                )
                # Single-replica harness with a blocked job must NOT claim a new pending job.
                self.assertEqual(
                    store.claim(
                        "example",
                        limit=1,
                        lease_seconds=30,
                        slot_names={"codex:pane": ("slot-pane-1",), "codex:tab": ("slot-1",)},
                        slot_limits={"codex": 1},
                    ),
                    [],
                )

                # Expired running job must be reclaimed ahead of older pending work.
                older_id, _ = store.enqueue(
                    NewJob(
                        workflow="example",
                        title="Older pending",
                        harness=Harness.DROID,
                        prompt="older",
                        dedupe_key="droid-older",
                        max_attempts=2,
                        placement=PlacementTarget.TAB,
                    )
                )
                running_id, _ = store.enqueue(
                    NewJob(
                        workflow="example",
                        title="Running job",
                        harness=Harness.DROID,
                        prompt="running",
                        dedupe_key="droid-running",
                        max_attempts=2,
                        placement=PlacementTarget.TAB,
                    )
                )
                claimed_two = store.claim(
                    "example",
                    limit=2,
                    lease_seconds=30,
                    slot_names={"droid:tab": ("d-1", "d-2")},
                    slot_limits={"droid": 2},
                )
                # Requeue the older job via a retryable error; let the newer job expire.
                by_id = {job.job_id: job for job in claimed_two}
                store.record_outcome(
                    by_id[older_id],
                    DispatchOutcome(
                        by_id[older_id].agent_name, AgentState.UNKNOWN, False, "p2", "herdr_timeout"
                    ),
                )
            with patch("herdr_orchestrator.store.time.time", return_value=200.0):
                recovered = store.claim(
                    "example",
                    limit=1,
                    lease_seconds=30,
                    slot_names={"droid:tab": ("d-1", "d-2")},
                    slot_limits={"droid": 1},
                )
            self.assertEqual(len(recovered), 1)
            self.assertEqual(recovered[0].job_id, running_id)
            self.assertTrue(recovered[0].recovery)

    def test_g5_generic_provider_401_403_status_code_lines_classify_as_auth_failure(self) -> None:
        """Guardrail for bf36d46: catch generic 401/403 status code lines in provider output."""
        for sample in (
            "Error: 401 status code (no body)",
            "403 status code: forbidden",
            "HTTP 401 status code",
            "API Error: 401 unauthorized",
        ):
            with self.subTest(sample=sample):
                self.assertIsNotNone(AUTH_FAILURE.search(sample))


if __name__ == "__main__":
    unittest.main()
