from __future__ import annotations

import re
import stat
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from herdr_orchestrator.delivery_protocol import DeliveryArtifactError, validate_artifact_path

BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,200}\Z")
_REPO_COMMON_CACHE_LIMIT = 128
_REPO_COMMON_CACHE: dict[tuple[Path, int, int, int, int], Path] = {}
_REPO_COMMON_LOCK = threading.Lock()


class GitWorkspaceError(RuntimeError):
    pass


class GitRunner(Protocol):
    def __call__(
        self,
        argv: list[str],
        *,
        cwd: str,
        capture_output: bool,
        text: bool,
        check: bool,
        timeout: int,
    ) -> subprocess.CompletedProcess[str]: ...


def _subprocess_git_runner(
    argv: list[str],
    *,
    cwd: str,
    capture_output: bool,
    text: bool,
    check: bool,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=cwd,
        capture_output=capture_output,
        text=text,
        check=check,
        timeout=timeout,
    )


@dataclass(frozen=True, slots=True)
class Worktree:
    path: Path
    branch: str
    base_commit: str


class GitWorkspace:
    def __init__(
        self,
        repository: Path,
        runtime_root: Path,
        slug: str,
        *,
        runner: GitRunner = _subprocess_git_runner,
    ) -> None:
        self.repository = _safe_absolute(repository)
        self.runtime_root = _safe_absolute(runtime_root)
        self.slug = slug
        self.runner = runner

    def base_commit(self) -> str:
        return self._git(self.repository, "rev-parse", "HEAD").stdout.strip()

    def create_integration(self, base_commit: str) -> Worktree:
        return self._create(
            self.runtime_root / "worktrees" / "integration",
            f"ho/{self.slug}/integration",
            base_commit,
        )

    def create_ticket(
        self,
        ticket_id: str,
        *,
        base_commit: str,
    ) -> Worktree:
        return self._create(
            self.runtime_root / "worktrees" / f"ticket-{ticket_id}",
            f"ho/{self.slug}/ticket-{ticket_id}",
            base_commit,
        )

    def validate_commit(self, worktree: Worktree) -> str:
        _validate_worktree_path(worktree.path, self.runtime_root)
        status = self._git(worktree.path, "status", "--porcelain=v2", "--branch").stdout
        commit = ""
        for line in status.splitlines():
            if line.startswith("# branch.oid "):
                commit = line.removeprefix("# branch.oid ").strip()
            elif not line.startswith("#") and line.strip():
                raise GitWorkspaceError(f"worktree_dirty: {worktree.path}")
        if not commit or commit == "(initial)":
            raise GitWorkspaceError("git_command_failed: rev-parse HEAD")
        if commit == worktree.base_commit:
            raise GitWorkspaceError(f"worktree_commit_missing: {worktree.branch}")
        if (
            self._git(
                worktree.path,
                "merge-base",
                "--is-ancestor",
                worktree.base_commit,
                commit,
                check=False,
            ).returncode
            != 0
        ):
            raise GitWorkspaceError(f"worktree_commit_diverged: {worktree.branch}")
        return commit

    def merge(self, integration: Worktree, ticket: Worktree) -> str:
        self.validate_commit(ticket)
        _validate_worktree_path(integration.path, self.runtime_root)
        process = self._git(
            integration.path,
            "merge",
            "--no-ff",
            "--no-edit",
            ticket.branch,
            check=False,
        )
        if process.returncode != 0:
            self._git(integration.path, "merge", "--abort", check=False)
            raise GitWorkspaceError(f"ticket_merge_failed: {ticket.branch}")
        return self._git(integration.path, "rev-parse", "HEAD").stdout.strip()

    def observe_worktree(
        self,
        path: Path,
        branch: str,
        base_commit: str,
        *,
        require_base_head: bool,
    ) -> Worktree | None:
        _validate_worktree_path(path, self.runtime_root)
        if not path.exists():
            return None
        worktree = Worktree(path, branch, base_commit)
        head = self._validate_ownership_and_head(path, worktree)
        if require_base_head and head != base_commit:
            raise GitWorkspaceError("delivery_worktree_create_conflict")
        if head != base_commit and not self.is_ancestor(path, base_commit, head):
            raise GitWorkspaceError("delivery_worktree_base_conflict")
        return worktree

    def observe_merge(
        self,
        integration: Worktree,
        *,
        parent: str,
        ticket_commit: str,
    ) -> str | None:
        current = self.head(integration)
        if current == parent:
            return None
        parents = self.parents(integration.path, current)
        if len(parents) != 2 or set(parents) != {parent, ticket_commit}:
            raise GitWorkspaceError("delivery_integration_merge_conflict")
        return current

    def parents(self, cwd: Path, commit: str) -> tuple[str, ...]:
        row = self.output(
            cwd,
            "rev-list",
            "--parents",
            "-n",
            "1",
            commit,
        ).split()
        if not row or row[0] != commit:
            raise GitWorkspaceError("delivery_git_query_failed")
        return tuple(row[1:])

    def find_merge(
        self,
        integration: Worktree,
        ticket_commit: str,
    ) -> tuple[str, str] | None:
        process = self._git(
            integration.path,
            "rev-list",
            "--merges",
            "--parents",
            "HEAD",
            check=False,
        )
        if process.returncode != 0:
            raise GitWorkspaceError("delivery_git_query_failed")
        for line in process.stdout.splitlines():
            row = line.split()
            if len(row) == 3 and ticket_commit in row[1:]:
                parent = row[1] if row[2] == ticket_commit else row[2]
                return parent, row[0]
        return None

    def head(self, worktree: Worktree) -> str:
        _validate_worktree_path(worktree.path, self.runtime_root)
        return self._git(worktree.path, "rev-parse", "HEAD").stdout.strip()

    def validate_clean(self, path: Path) -> None:
        _validate_worktree_path(path, self.runtime_root)
        if self._git(path, "status", "--porcelain").stdout.strip():
            raise GitWorkspaceError(f"delivery_worktree_dirty: {path}")

    def succeeds(self, cwd: Path, *args: str) -> bool:
        self._validate_git_cwd(cwd)
        return self._git(cwd, *args, check=False).returncode == 0

    def is_ancestor(self, cwd: Path, ancestor: str, descendant: str) -> bool:
        return self.succeeds(cwd, "merge-base", "--is-ancestor", ancestor, descendant)

    def output(self, cwd: Path, *args: str) -> str:
        self._validate_git_cwd(cwd)
        process = self._git(cwd, *args, check=False)
        if process.returncode != 0 or not process.stdout.strip():
            raise GitWorkspaceError("delivery_git_query_failed")
        return process.stdout.strip()

    def validate_ownership(self, expected_path: Path, worktree: Worktree) -> str:
        return self._validate_ownership_and_head(expected_path, worktree)

    def _validate_ownership_and_head(self, expected_path: Path, worktree: Worktree) -> str:
        try:
            expected = _safe_absolute(expected_path)
            actual = _safe_absolute(worktree.path)
            _validate_worktree_path(expected, self.runtime_root)
            _validate_worktree_path(actual, self.runtime_root)
        except GitWorkspaceError as exc:
            raise GitWorkspaceError("delivery_worktree_ownership_invalid") from exc
        if (
            actual != expected
            or not expected.is_dir()
            or not BRANCH.fullmatch(worktree.branch)
            or ".." in worktree.branch
        ):
            raise GitWorkspaceError("delivery_worktree_ownership_invalid")
        repository_common = self._repository_common_dir()
        process = self._git(
            expected,
            "rev-parse",
            "--git-common-dir",
            "--show-toplevel",
            "HEAD",
            f"refs/heads/{worktree.branch}",
            "--symbolic-full-name",
            "HEAD",
            check=False,
        )
        if process.returncode != 0:
            raise GitWorkspaceError("delivery_worktree_ownership_invalid")
        lines = process.stdout.splitlines()
        if len(lines) != 5:
            raise GitWorkspaceError("delivery_worktree_ownership_invalid")
        worktree_common = (expected / Path(lines[0])).resolve()
        worktree_root = Path(lines[1]).resolve()
        head_sha, branch_sha, symbolic_head = lines[2], lines[3], lines[4]
        if (
            worktree_common != repository_common
            or worktree_root != expected
            or symbolic_head != f"refs/heads/{worktree.branch}"
            or not head_sha
            or head_sha != branch_sha
        ):
            raise GitWorkspaceError("delivery_worktree_ownership_invalid")
        return head_sha

    def _repository_common_dir(self) -> Path:
        cache_key: tuple[Path, int, int, int, int] | None = None
        if self.runner is _subprocess_git_runner:
            try:
                metadata = (self.repository / ".git").lstat()
            except OSError:
                metadata = None
            if metadata is not None:
                is_dir = stat.S_ISDIR(metadata.st_mode)
                cache_key = (
                    self.repository,
                    metadata.st_dev,
                    metadata.st_ino,
                    0 if is_dir else metadata.st_mtime_ns,
                    0 if is_dir else metadata.st_size,
                )
                with _REPO_COMMON_LOCK:
                    cached = _REPO_COMMON_CACHE.get(cache_key)
                if cached is not None:
                    return cached
        common_dir = self._git_path(self.repository, "rev-parse", "--git-common-dir")
        if cache_key is not None:
            with _REPO_COMMON_LOCK:
                if len(_REPO_COMMON_CACHE) >= _REPO_COMMON_CACHE_LIMIT:
                    _REPO_COMMON_CACHE.clear()
                _REPO_COMMON_CACHE[cache_key] = common_dir
        return common_dir

    def _git_path(self, cwd: Path, *args: str) -> Path:
        return (cwd / Path(self.output(cwd, *args))).resolve()

    def _validate_git_cwd(self, cwd: Path) -> None:
        candidate = _safe_absolute(cwd)
        if candidate != self.repository and not candidate.is_relative_to(self.runtime_root):
            raise GitWorkspaceError("delivery_git_query_failed")

    def _create(self, path: Path, branch: str, base_commit: str) -> Worktree:
        if not BRANCH.fullmatch(branch):
            raise GitWorkspaceError("worktree_branch_invalid")
        _validate_worktree_path(path, self.runtime_root)
        if path.exists():
            current_branch = self._git(
                path,
                "branch",
                "--show-current",
            ).stdout.strip()
            if current_branch != branch:
                raise GitWorkspaceError(f"worktree_path_conflict: {path}")
            return Worktree(path, branch, base_commit)
        path.parent.mkdir(parents=True, exist_ok=True)
        _validate_worktree_path(path, self.runtime_root)
        process = self._git(
            self.repository,
            "worktree",
            "add",
            "-b",
            branch,
            str(path),
            base_commit,
            check=False,
        )
        if process.returncode != 0:
            raise GitWorkspaceError(f"worktree_create_failed: {branch}")
        return Worktree(path, branch, base_commit)

    def _git(
        self,
        cwd: Path,
        *args: str,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        try:
            process = self.runner(
                ["git", *args],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitWorkspaceError("git_command_timeout") from exc
        except OSError as exc:
            raise GitWorkspaceError("git_unavailable") from exc
        if check and process.returncode != 0:
            raise GitWorkspaceError(f"git_command_failed: {' '.join(args)}")
        return process


def _safe_absolute(path: Path) -> Path:
    try:
        return validate_artifact_path(path.expanduser().absolute())
    except DeliveryArtifactError as exc:
        raise GitWorkspaceError("worktree_path_invalid") from exc
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise GitWorkspaceError("worktree_path_invalid") from exc


def _validate_worktree_path(path: Path, root: Path) -> None:
    candidate = _safe_absolute(path)
    runtime = _safe_absolute(root)
    if not candidate.is_relative_to(runtime):
        raise GitWorkspaceError("worktree_path_invalid")
