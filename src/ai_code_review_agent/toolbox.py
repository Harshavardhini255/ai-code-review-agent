"""Agent toolbox: the review capabilities shared by the CLI, web UI, MCP and ADK.

Every function here is plain Python with typed, simple arguments and a
docstring. That is deliberate: MCP servers and Google ADK agents derive a
tool schema from exactly that shape, so the same implementation can be
exposed as an MCP tool, an ADK ``FunctionTool``, or a direct function call
without a second code path.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

from .git_utils import GitError, get_diff, get_working_diff
from .impact import Impact, analyze_diff, estimate_tokens, impact_context
from .modes import (
    MODES,
    build_context,
    comparison_payload,
    full_codebase_context,
    run_comparison,
)
from .reviewer import review_code

MAX_CALLER_SOURCES = 12


def _resolve_root(root: str | None) -> str:
    candidate = Path(root or ".").expanduser()
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise ValueError(f"Could not resolve project root: {exc}") from exc
    if not resolved.is_dir():
        raise ValueError(f"Project root not found: {root}")
    return str(resolved)


def _require_diff(diff: str) -> str:
    if not isinstance(diff, str):
        raise ValueError("`diff` must be a string.")
    if not diff.strip():
        raise ValueError("Paste a diff to analyze.")
    return diff


def build_impact_payload(impact: Impact, *, diff: str, root: str) -> dict[str, Any]:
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
                "source": caller.source if index < MAX_CALLER_SOURCES else "",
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


def load_diff(path: str = "", root: str = ".", staged: bool = False, base: str = "") -> dict[str, Any]:
    """Load a unified diff from a file or from git, ready for the review tools.

    Call this first when the user names a `.diff`/`.patch` file or asks about
    "the current changes". Omit `path` to read git changes in the project.

    Args:
        path: Diff or patch file, relative to the project root. Empty means read git.
        root: Project directory to read from.
        staged: Read staged git changes instead of unstaged ones.
        base: Git ref to compare with, for example "origin/main".
    """
    project = _resolve_root(root)
    if path:
        target = Path(path)
        if not target.is_absolute():
            target = Path(project) / target
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ValueError(f"Could not read diff file: {exc}") from exc
        source = str(target)
    else:
        try:
            if base:
                result = get_diff(base=base, cwd=project)
            elif staged:
                result = get_diff(staged=True, cwd=project)
            else:
                result = get_working_diff(cwd=project)
        except GitError as exc:
            raise ValueError(str(exc)) from exc
        text = result.diff
        source = result.source

    if not text.strip():
        return {"ok": True, "diff": "", "source": source, "empty": True, "message": "No changes found."}
    return {
        "ok": True,
        "diff": text,
        "source": source,
        "empty": False,
        "lines": len(text.splitlines()),
        "chars": len(text),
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


def analyze_impact(diff: str, root: str = ".") -> dict[str, Any]:
    """Find the functions a unified diff changes and every project function that calls them.

    Use this before reviewing a patch to see the blast radius: the changed
    functions, the callers that may now break, and the token cost of sending
    that context to a model.

    Args:
        diff: A unified diff, for example the output of `git diff`.
        root: Project directory used to resolve imports and scan for callers.
    """
    base = _resolve_root(root)
    impact = analyze_diff(_require_diff(diff), root=base)
    return build_impact_payload(impact, diff=diff, root=base)


def review_diff(diff: str, root: str = ".", mode: str = "smart") -> dict[str, Any]:
    """Review a unified diff and return structured findings with file and line numbers.

    `mode` chooses the context sent to the model: "diff" sends the patch only,
    "full" sends the whole project, and "smart" sends the patch plus the
    changed functions and their callers found with AST and a call graph.

    Args:
        diff: A unified diff to review.
        root: Project directory used for smart-context impact analysis.
        mode: One of "diff", "full", or "smart".
    """
    if mode not in MODES:
        raise ValueError(f"Unknown mode: {mode!r}. Choose one of {', '.join(MODES)}.")
    base = _resolve_root(root)
    text = _require_diff(diff)
    impact = analyze_diff(text, root=base)
    context = build_context(mode, diff=text, root=base, impact=impact)
    result = review_code(filename="changes.diff", diff=text, context=context)
    return {
        "ok": True,
        "mode": mode,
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
            }
            for finding in result.findings
        ],
        "usage": result.usage,
        "changed_functions": [function.location for function in impact.changed],
        "callers": [caller.location for caller in impact.callers],
    }


def compare_modes(diff: str, root: str = ".", modes: str = "diff,full,smart") -> dict[str, Any]:
    """Review the same diff with three context strategies and compare findings, tokens and time.

    This is the evidence half of the agent: it shows that a diff-only review
    misses a broken caller, that full-codebase review finds it, and what the
    smart-context review costs by comparison.

    Args:
        diff: A unified diff to review with every strategy.
        root: Project directory used for caller analysis and full-codebase context.
        modes: Comma-separated subset of "diff", "full", "smart".
    """
    base = _resolve_root(root)
    text = _require_diff(diff)
    selected = [mode.strip().lower() for mode in modes.split(",") if mode.strip()]
    unknown = [mode for mode in selected if mode not in MODES]
    if unknown:
        raise ValueError(f"Unknown mode(s): {', '.join(unknown)}. Choose from {', '.join(MODES)}.")
    if not selected:
        raise ValueError("Pick at least one review mode.")
    impact = analyze_diff(text, root=base)
    rows = run_comparison(
        diff=text,
        root=base,
        modes=selected,
        filename="changes.diff",
        impact=impact,
    )
    return build_compare_payload(impact, rows, model=os.environ.get("AICR_MODEL"))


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
        "description": "Find the functions a git diff changes and the project functions that call them.",
        "parameters": {
            "type": "object",
            "properties": {
                "diff": {"type": "string", "description": "Unified diff (git diff output)."},
                "root": {"type": "string", "description": "Project directory to scan.", "default": "."},
            },
            "required": ["diff"],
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
        "description": "Review a unified diff and return structured findings with file and line numbers.",
        "parameters": {
            "type": "object",
            "properties": {
                "diff": {"type": "string", "description": "Unified diff to review."},
                "root": {"type": "string", "description": "Project directory for impact analysis.", "default": "."},
                "mode": {
                    "type": "string",
                    "enum": list(MODES),
                    "description": "Context strategy: patch only, full project, or smart call-graph context.",
                    "default": "smart",
                },
            },
            "required": ["diff"],
        },
    },
    {
        "name": "compare_modes",
        "function": compare_modes,
        "description": "Review one diff with diff-only, full-codebase and smart context, then compare tokens and time.",
        "parameters": {
            "type": "object",
            "properties": {
                "diff": {"type": "string", "description": "Unified diff to review."},
                "root": {"type": "string", "description": "Project directory to scan.", "default": "."},
                "modes": {
                    "type": "string",
                    "description": "Comma-separated subset of diff,full,smart.",
                    "default": "diff,full,smart",
                },
            },
            "required": ["diff"],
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
