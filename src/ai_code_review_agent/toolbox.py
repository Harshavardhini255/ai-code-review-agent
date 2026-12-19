"""Agent toolbox: the review capabilities shared by the CLI, web UI, MCP and ADK.

Every function here is plain Python with typed, simple arguments and a
docstring. That is deliberate: MCP servers and Google ADK agents derive a
tool schema from exactly that shape, so the same implementation can be
exposed as an MCP tool, an ADK ``FunctionTool``, or a direct function call
without a second code path.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import __version__
from .git_utils import GitError, get_diff, get_head_state, get_working_diff
from .impact import Impact, analyze_diff, estimate_tokens, impact_context
from .modes import (
    MODES,
    comparison_payload,
    full_codebase_context,
    review_mode,
    run_comparison,
)

MAX_CALLER_SOURCES = 12
MAX_INLINE_DIFF_TOKENS = 6_000
MAX_DIFF_PREVIEW_CHARS = 3_000


def _resolve_root(root: str | None) -> str:
    candidate = Path(root or ".").expanduser()
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise ValueError(f"Could not resolve project root: {exc}") from exc
    if not resolved.is_dir():
        raise ValueError(f"Project root not found: {root}")
    return str(resolved)


_PR_URL_RE = re.compile(
    r"^https://github\.com/(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+)/pull/(?P<num>\d+)(?:[/?#].*)?$"
)


def _github_pr_diff_url(value: str) -> str | None:
    match = _PR_URL_RE.match(value.strip())
    if not match:
        if value.strip().startswith("https://github.com/") and "/pull/" in value:
            # Accept .diff/.patch URLs as-is.
            clean = value.strip()
            if clean.endswith(".diff") or clean.endswith(".patch"):
                return clean
        return None
    return (
        f"https://github.com/{match.group('owner')}/{match.group('repo')}"
        f"/pull/{match.group('num')}.diff"
    )


def _github_pr_api_url(value: str) -> str | None:
    match = _PR_URL_RE.match(value.strip())
    if not match:
        return None
    return (
        f"https://api.github.com/repos/{match.group('owner')}/{match.group('repo')}"
        f"/issues/{match.group('num')}/comments"
    )


def fetch_pr_diff(pr_url: str, *, timeout: int = 20) -> tuple[str, str]:
    """Fetch a GitHub pull request diff as unified diff text."""
    diff_url = _github_pr_diff_url(pr_url)
    if not diff_url:
        raise ValueError("Expected a GitHub pull request URL like https://github.com/owner/repo/pull/123")
    req = Request(diff_url, headers={"User-Agent": f"aicr-review/{__version__}"})
    try:
        with urlopen(req, timeout=timeout) as resp:  # noqa: S310 - user-requested GitHub PR URL
            body = resp.read()
    except HTTPError as exc:
        raise ValueError(f"Could not fetch PR diff ({exc.code}): {diff_url}") from exc
    except URLError as exc:
        raise ValueError(f"Could not fetch PR diff: {exc.reason}") from exc
    except OSError as exc:
        raise ValueError(f"Could not fetch PR diff: {exc}") from exc
    return body.decode("utf-8", errors="replace"), diff_url


def post_pr_comment(
    pr_url: str,
    body: str,
    *,
    token: str | None = None,
    timeout: int = 20,
) -> dict[str, Any]:
    """Post a review comment to a GitHub pull request.

    The token is read from GITHUB_TOKEN or GH_TOKEN when not supplied. In GitHub
    Actions, pass the built-in ``secrets.GITHUB_TOKEN`` as GITHUB_TOKEN.
    """
    api_url = _github_pr_api_url(pr_url)
    if not api_url:
        raise ValueError("Expected a GitHub pull request URL like https://github.com/owner/repo/pull/123")
    if not body.strip():
        raise ValueError("Comment body must not be empty.")
    token = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if not token:
        raise ValueError("Set GITHUB_TOKEN (or GH_TOKEN) to post a pull request comment.")

    req = Request(
        api_url,
        data=json.dumps({"body": body}).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": f"aicr-review/{__version__}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urlopen(req, timeout=timeout) as resp:  # noqa: S310 - trusted api.github.com URL
            raw = resp.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise ValueError(f"Could not post PR comment ({exc.code}): {detail}") from exc
    except URLError as exc:
        raise ValueError(f"Could not post PR comment: {exc.reason}") from exc
    except OSError as exc:
        raise ValueError(f"Could not post PR comment: {exc}") from exc
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        data = {}
    return {
        "ok": True,
        "api_url": api_url,
        "url": data.get("html_url", "") if isinstance(data, dict) else "",
        "id": data.get("id") if isinstance(data, dict) else None,
    }


def build_impact_payload(
    impact: Impact,
    *,
    diff: str,
    root: str,
    include_sources: bool = True,
) -> dict[str, Any]:
    """JSON shape for impact analysis: changed functions, callers, token sizes."""
    context = impact_context(impact)
    diff_tokens = estimate_tokens(diff)
    context_tokens = estimate_tokens(context)
    full_tokens = estimate_tokens(full_codebase_context(root))
    callers = []
    for index, caller in enumerate(impact.callers):
        callers.append(
            {
                "path": caller.path,
                "function": caller.function,
                "target": caller.target,
                "line": caller.line,
                "location": caller.location,
                # The first few bodies are what a UI renders; listing all is
                # enough for the rest without shipping a second copy of the repo.
                "source": caller.source if include_sources and index < MAX_CALLER_SOURCES else "",
            }
        )
    return {
        "ok": True,
        "root": root,
        "changed": [
            {
                "path": function.path,
                "function": function.name,
                "start": function.start,
                "end": function.end,
                "location": function.location,
                "added": function.added,
            }
            for function in impact.changed
        ],
        "callers": callers,
        "files": impact.files,
        "truncated": impact.truncated,
        "diff_tokens": diff_tokens,
        "context_tokens": context_tokens,
        "smart_prompt_tokens": diff_tokens + context_tokens,
        "full_codebase_tokens": full_tokens,
        "full_prompt_tokens": diff_tokens + full_tokens,
        "context_chars": len(context),
    }


def build_compare_payload(impact: Impact, rows: list[Any], *, model: str | None = None) -> dict[str, Any]:
    """JSON shape for the three-mode comparison plus impact counts."""
    payload = comparison_payload(rows, model=model)
    payload.update({"ok": True, "changed": len(impact.changed), "callers": len(impact.callers)})
    return payload


def _read_diff_source(
    *,
    path: str = "",
    root: str = ".",
    staged: bool = False,
    base: str = "",
) -> tuple[str, str, str]:
    """Return (diff text, source label, resolved project root)."""
    project = _resolve_root(root)
    if path:
        target = Path(path)
        if not target.is_absolute():
            target = Path(project) / target
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ValueError(f"Could not read diff file: {exc}") from exc
        return text, str(target), project

    try:
        if base:
            result = get_diff(base=base, cwd=project)
        elif staged:
            result = get_diff(staged=True, cwd=project)
        else:
            result = get_working_diff(cwd=project)
    except GitError as exc:
        raise ValueError(str(exc)) from exc
    return result.diff, result.source, project


def _resolve_diff_text(
    diff: str,
    *,
    root: str,
    base: str = "",
    diff_file: str = "",
    staged: bool = False,
) -> tuple[str, str]:
    """Use an inline diff, a diff file, or git, in that order."""
    if diff and diff.strip():
        return diff, "inline"
    text, source, _ = _read_diff_source(path=diff_file, root=root, staged=staged, base=base)
    if not text.strip():
        raise ValueError("No changes found. Pass a diff, base='HEAD~1', or staged=True.")
    return text, source


def load_diff(path: str = "", root: str = ".", staged: bool = False, base: str = "") -> dict[str, Any]:
    """Load a unified diff from a file or from git, ready for the review tools.

    Call this first when the user names a `.diff`/`.patch` file or asks about
    "the current changes". Omit `path` to read git changes in the project.
    If the diff is small it is returned inline. A large diff comes back as a
    preview with `too_large: true`: pass `base` or `diff_file` to the review
    tools instead of copying the patch through the conversation.

    Args:
        path: Diff or patch file, relative to the project root. Empty means read git.
        root: Project directory to read from.
        staged: Read staged git changes instead of unstaged ones.
        base: Git ref to compare with, for example "origin/main".
    """
    text, source, project = _read_diff_source(path=path, root=root, staged=staged, base=base)
    from_file = bool(path)

    if not text.strip():
        if from_file:
            message = "The diff file is empty."
            hint = "Check the file, or call load_diff with base='HEAD~1' to read a commit."
        elif base:
            message = f"No changes between HEAD and {base}."
            hint = "The ref may already be merged, or it may point at the same commit."
        else:
            message = "No uncommitted or staged changes."
            hint = (
                "Pass base='HEAD~1' to review the last commit, or base='origin/main' "
                "for the whole branch."
            )
        payload: dict[str, Any] = {
            "ok": True,
            "diff": "",
            "source": source,
            "empty": True,
            "message": message,
            "hint": hint,
        }
        state = get_head_state(project)
        if state:
            payload["head"] = state
        return payload

    tokens = estimate_tokens(text)
    if tokens > MAX_INLINE_DIFF_TOKENS:
        return {
            "ok": True,
            "source": source,
            "empty": False,
            "too_large": True,
            "tokens": tokens,
            "lines": len(text.splitlines()),
            "preview": text[:MAX_DIFF_PREVIEW_CHARS],
            "message": (
                f"This diff is ~{tokens} tokens, too large to pass through the conversation. "
                "Do not paste it. Call analyze_impact, review_diff or compare_modes with "
                "base='<ref>' or diff_file='<path>'; they load and chunk it server-side."
            ),
        }
    return {
        "ok": True,
        "diff": text,
        "source": source,
        "empty": False,
        "lines": len(text.splitlines()),
        "chars": len(text),
        "tokens": tokens,
    }


def read_file(path: str, root: str = ".", start: int = 0, end: int = 0) -> dict[str, Any]:
    """Read a project file, optionally a line range, to inspect a caller or callee.

    Args:
        path: File path relative to the project root.
        root: Project directory; reads cannot escape it.
        start: First line to return, 1-based. Zero means the beginning.
        end: Last line to return, inclusive. Zero means the end of the file.
    """
    project = Path(_resolve_root(root))
    target = (project / path).expanduser().resolve()
    if not target.is_relative_to(project):
        raise ValueError("Path escapes the project root.")
    if not target.is_file():
        raise ValueError(f"File not found: {path}")
    text = target.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    relative = target.relative_to(project).as_posix()

    if start or end:
        first = max(1, start or 1)
        last = min(len(lines), end or len(lines))
        if first > last:
            raise ValueError(f"Invalid line range {first}-{last} for {relative} ({len(lines)} lines).")
        body = "\n".join(f"{number:>5}  {lines[number - 1]}" for number in range(first, last + 1))
        return {
            "ok": True,
            "path": relative,
            "start": first,
            "end": last,
            "content": body,
            "truncated": last < len(lines),
        }

    truncated = len(text) > 20_000
    return {
        "ok": True,
        "path": relative,
        "lines": len(lines),
        "content": text[:20_000],
        "truncated": truncated,
    }


def analyze_impact(
    diff: str = "",
    root: str = ".",
    base: str = "",
    diff_file: str = "",
    staged: bool = False,
    include_sources: bool = False,
) -> dict[str, Any]:
    """Find the functions a unified diff changes and every project function that calls them.

    Use this before reviewing a patch to see the blast radius: the changed
    functions, the callers that may now break, and the token cost of sending
    that context to a model. Omit `diff` to have the server read git changes
    (`base`/`staged`) or a saved patch (`diff_file`), which keeps huge diffs
    out of the conversation.

    Args:
        diff: A unified diff, for example the output of `git diff`. Optional.
        root: Project directory used to resolve imports and scan for callers.
        base: Git ref to compare with, for example "origin/main".
        diff_file: Path to a .diff/.patch file, relative to the project root.
        staged: Read staged git changes instead of unstaged ones.
        include_sources: Include caller bodies. Off by default so agent context
            stays small; `review_diff` includes the bodies internally.
    """
    project = _resolve_root(root)
    text, source = _resolve_diff_text(
        diff, root=project, base=base, diff_file=diff_file, staged=staged
    )
    impact = analyze_diff(text, root=project)
    payload = build_impact_payload(
        impact, diff=text, root=project, include_sources=include_sources
    )
    payload["source"] = source
    return payload


def review_diff(
    diff: str = "",
    root: str = ".",
    mode: str = "smart",
    base: str = "",
    diff_file: str = "",
    staged: bool = False,
) -> dict[str, Any]:
    """Review a unified diff and return structured findings with file and line numbers.

    `mode` chooses the context sent to the model: "diff" sends the patch only,
    "full" sends the whole project, and "smart" sends the patch plus the
    changed functions and their callers found with AST and a call graph. Large
    diffs are split into chunks that fit the model limit.

    Args:
        diff: A unified diff to review. Optional; omit to read git or a file.
        root: Project directory used for smart-context impact analysis.
        mode: One of "diff", "full", or "smart".
        base: Git ref to compare with, e.g. "HEAD~1" or "origin/main".
        diff_file: Path to a .diff/.patch file, relative to the project root.
        staged: Review staged git changes.
    """
    if mode not in MODES:
        raise ValueError(f"Unknown mode: {mode!r}. Choose one of {', '.join(MODES)}.")
    project = _resolve_root(root)
    text, source = _resolve_diff_text(
        diff, root=project, base=base, diff_file=diff_file, staged=staged
    )
    impact = analyze_diff(text, root=project)
    result = review_mode(
        mode=mode,
        diff=text,
        root=project,
        filename="changes.diff",
        impact=impact,
    )
    return {
        "ok": True,
        "mode": mode,
        "source": source,
        "verdict": result.verdict,
        "summary": result.summary,
        "findings": [
            {
                "severity": finding.severity,
                "category": finding.category,
                "location": finding.location,
                "issue": finding.issue,
                "evidence": finding.evidence,
                "suggestion": finding.suggestion,
                "corrected_code": finding.corrected_code,
            }
            for finding in result.findings
        ],
        "usage": result.usage,
        "chunks": result.chunks,
        "truncated": result.truncated,
        "changed_functions": [function.location for function in impact.changed],
        "callers": [caller.location for caller in impact.callers],
    }


def compare_modes(
    diff: str = "",
    root: str = ".",
    modes: str = "diff,full,smart",
    base: str = "",
    diff_file: str = "",
    staged: bool = False,
) -> dict[str, Any]:
    """Review the same diff with three context strategies and compare findings, tokens and time.

    This is the evidence half of the agent: it shows that a diff-only review
    misses a broken caller, that full-codebase review finds it, and what the
    smart-context review costs by comparison. Large diffs are chunked per mode.

    Args:
        diff: A unified diff to review with every strategy. Optional.
        root: Project directory used for caller analysis and full-codebase context.
        modes: Comma-separated subset of "diff", "full", "smart".
        base: Git ref to compare with, e.g. "HEAD~1" or "origin/main".
        diff_file: Path to a .diff/.patch file, relative to the project root.
        staged: Compare staged git changes.
    """
    project = _resolve_root(root)
    text, source = _resolve_diff_text(
        diff, root=project, base=base, diff_file=diff_file, staged=staged
    )
    selected = [mode.strip().lower() for mode in modes.split(",") if mode.strip()]
    unknown = [mode for mode in selected if mode not in MODES]
    if unknown:
        raise ValueError(f"Unknown mode(s): {', '.join(unknown)}. Choose from {', '.join(MODES)}.")
    if not selected:
        raise ValueError("Pick at least one review mode.")
    impact = analyze_diff(text, root=project)
    rows = run_comparison(
        diff=text,
        root=project,
        modes=selected,
        filename="changes.diff",
        impact=impact,
    )
    payload = build_compare_payload(impact, rows, model=os.environ.get("AICR_MODEL"))
    payload["source"] = source
    return payload


# --- Generic tool calling -------------------------------------------------
# A small registry lets any OpenAI-compatible agent loop (or a test) discover
# and dispatch the same tools without importing the MCP or ADK packages.

TOOLS: list[dict[str, Any]] = [
    {
        "name": "load_diff",
        "function": load_diff,
        "description": "Load a unified diff from a .diff/.patch file or from git changes in the project.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Diff file relative to the project root; empty means read git."},
                "root": {"type": "string", "description": "Project directory to read from.", "default": "."},
                "staged": {"type": "boolean", "description": "Read staged git changes.", "default": False},
                "base": {"type": "string", "description": "Git ref to compare with, e.g. origin/main."},
            },
            "required": [],
        },
    },
    {
        "name": "analyze_impact",
        "function": analyze_impact,
        "description": "Find the functions a git diff changes and the project functions that call them. Omit diff to load from base or diff_file.",
        "parameters": {
            "type": "object",
            "properties": {
                "diff": {"type": "string", "description": "Unified diff (git diff output). Optional."},
                "root": {"type": "string", "description": "Project directory to scan.", "default": "."},
                "base": {"type": "string", "description": "Git ref to compare with, e.g. HEAD~1 or origin/main."},
                "diff_file": {"type": "string", "description": "Path to a .diff/.patch file, relative to root."},
                "staged": {"type": "boolean", "description": "Read staged git changes.", "default": False},
                "include_sources": {
                    "type": "boolean",
                    "description": "Include caller source bodies (can be large); off by default.",
                    "default": False,
                },
            },
            "required": [],
        },
    },
    {
        "name": "read_file",
        "function": read_file,
        "description": "Read a project file or line range to inspect a caller or callee.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path relative to the project root."},
                "root": {"type": "string", "description": "Project directory.", "default": "."},
                "start": {"type": "integer", "description": "First line, 1-based.", "default": 0},
                "end": {"type": "integer", "description": "Last line, inclusive.", "default": 0},
            },
            "required": ["path"],
        },
    },
    {
        "name": "review_diff",
        "function": review_diff,
        "description": "Review a unified diff and return structured findings with file and line numbers. Large diffs are chunked automatically. Omit diff to load from base or diff_file.",
        "parameters": {
            "type": "object",
            "properties": {
                "diff": {"type": "string", "description": "Unified diff to review. Optional."},
                "root": {"type": "string", "description": "Project directory for impact analysis.", "default": "."},
                "mode": {
                    "type": "string",
                    "enum": list(MODES),
                    "description": "Context strategy: patch only, full project, or smart call-graph context.",
                    "default": "smart",
                },
                "base": {"type": "string", "description": "Git ref to compare with, e.g. HEAD~1 or origin/main."},
                "diff_file": {"type": "string", "description": "Path to a .diff/.patch file, relative to root."},
                "staged": {"type": "boolean", "description": "Review staged git changes.", "default": False},
            },
            "required": [],
        },
    },
    {
        "name": "compare_modes",
        "function": compare_modes,
        "description": "Review one diff with diff-only, full-codebase and smart context, then compare tokens and time. Omit diff to load from base or diff_file.",
        "parameters": {
            "type": "object",
            "properties": {
                "diff": {"type": "string", "description": "Unified diff to review. Optional."},
                "root": {"type": "string", "description": "Project directory to scan.", "default": "."},
                "modes": {
                    "type": "string",
                    "description": "Comma-separated subset of diff,full,smart.",
                    "default": "diff,full,smart",
                },
                "base": {"type": "string", "description": "Git ref to compare with, e.g. HEAD~1 or origin/main."},
                "diff_file": {"type": "string", "description": "Path to a .diff/.patch file, relative to root."},
                "staged": {"type": "boolean", "description": "Compare staged git changes.", "default": False},
            },
            "required": [],
        },
    },
]


def tool_schemas() -> list[dict[str, Any]]:
    """Return OpenAI-style function schemas for every toolbox tool."""
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["parameters"],
            },
        }
        for tool in TOOLS
    ]


def dispatch(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Call a toolbox tool by name, the way a model's tool call would."""
    for tool in TOOLS:
        if tool["name"] == name:
            function: Callable[..., dict[str, Any]] = tool["function"]
            return function(**(arguments or {}))
    known = ", ".join(tool["name"] for tool in TOOLS)
    raise ValueError(f"Unknown tool: {name!r}. Known tools: {known}.")
