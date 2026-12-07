from __future__ import annotations

import subprocess
from dataclasses import dataclass


class GitError(RuntimeError):
    """Raised when a git command fails."""


@dataclass
class DiffResult:
    diff: str
    source: str  # e.g. "staged", "unstaged", "working"


def _run_git(args: list[str], cwd: str | None = None) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError as exc:
        raise GitError("git is not installed or not on PATH.") from exc
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip()
        raise GitError(f"git {' '.join(args)} failed: {msg}")
    return proc.stdout


def is_git_repo(cwd: str | None = None) -> bool:
    try:
        out = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=cwd)
        return out.strip() == "true"
    except GitError:
        return False


def get_repo_root(cwd: str | None = None) -> str | None:
    """Absolute path of the repository's top-level directory, or None."""
    try:
        out = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd)
    except GitError:
        return None
    return out.strip() or None


def get_diff(
    *,
    staged: bool = False,
    path: str | None = None,
    cwd: str | None = None,
    base: str | None = None,
) -> DiffResult:
    """Return a git diff.

    - `base` set: everything from merge-base(base, HEAD) to HEAD (PR/CI use).
    - `staged`: staged changes only.
    - otherwise: unstaged changes.
    """
    if base:
        args = ["diff", f"{base}...HEAD"]
        source = f"{base}...HEAD"
    else:
        args = ["diff"]
        source = "staged" if staged else "unstaged"
        if staged:
            args.append("--staged")
    if path:
        args.extend(["--", path])
    diff = _run_git(args, cwd=cwd)
    return DiffResult(diff=diff.strip(), source=source)


def get_working_diff(*, path: str | None = None, cwd: str | None = None) -> DiffResult:
    """Return unstaged diff; if empty, fall back to staged diff."""
    unstaged = get_diff(staged=False, path=path, cwd=cwd)
    if unstaged.diff:
        return unstaged
    staged = get_diff(staged=True, path=path, cwd=cwd)
    if staged.diff:
        return staged
    return DiffResult(diff="", source="working")


def get_changed_files(*, staged: bool = False, cwd: str | None = None) -> list[str]:
    args = ["diff", "--name-only"]
    if staged:
        args.append("--staged")
    out = _run_git(args, cwd=cwd)
    return [line.strip() for line in out.splitlines() if line.strip()]


def get_head_state(cwd: str | None = None) -> dict[str, str]:
    """Branch, commit and subject for the current HEAD, or an empty dict."""
    try:
        return {
            "branch": _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd).strip(),
            "commit": _run_git(["rev-parse", "--short", "HEAD"], cwd=cwd).strip(),
            "subject": _run_git(["log", "-1", "--pretty=%s"], cwd=cwd).strip(),
        }
    except GitError:
        return {}
