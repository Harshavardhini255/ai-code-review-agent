from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .git_utils import GitError, get_diff, get_working_diff
from .reviewer import ReviewError, ReviewResult, review_code

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
SEVERITY_ICON = {"high": "[HIGH]", "medium": "[MEDIUM]", "low": "[LOW]"}


def _read_file(path: str) -> str:
    p = Path(path)
    if not p.exists():
        raise ReviewError(f"File not found: {path}")
    if not p.is_file():
        raise ReviewError(f"Not a file: {path}")
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ReviewError(f"Could not read {path}: {exc}") from exc


def _format_text(result: ReviewResult, target: str) -> str:
    lines: list[str] = []
    lines.append("=" * 72)
    lines.append("AI CODE REVIEW REPORT")
    lines.append("=" * 72)
    lines.append(f"Target: {target}")
    lines.append(f"Verdict: {result.verdict.upper()}")
    lines.append("")
    lines.append("Summary:")
    lines.append(result.summary or "(no summary)")
    lines.append("")

    if not result.findings:
        lines.append("No issues found.")
        return "\n".join(lines)

    findings = sorted(result.findings, key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.category))
    lines.append(f"Findings ({len(findings)}):")
    for i, f in enumerate(findings, start=1):
        icon = SEVERITY_ICON.get(f.severity, f"[{f.severity.upper()}]")
        lines.append("-" * 72)
        lines.append(f"{i}. {icon} [{f.category}] {f.location}")
        lines.append(f"   Issue: {f.issue}")
        if f.evidence:
            lines.append(f"   Evidence: {f.evidence}")
        if f.suggestion:
            lines.append(f"   Suggestion: {f.suggestion}")
    lines.append("-" * 72)
    counts = {"high": 0, "medium": 0, "low": 0}
    for f in findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1
    lines.append(
        "Totals: "
        + ", ".join(f"{k}={counts.get(k, 0)}" for k in ["high", "medium", "low"])
        + f", total={len(findings)}"
    )
    return "\n".join(lines)


def _print_result(result: ReviewResult, target: str, fmt: str) -> None:
    if fmt == "json":
        print(json.dumps(result.raw, indent=2, ensure_ascii=False))
    else:
        print(_format_text(result, target))


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--model", help="Model name (default: AICR_MODEL or gpt-4o-mini)")
    parser.add_argument("--base-url", help="API base URL (default: AICR_BASE_URL or https://api.openai.com/v1)")
    parser.add_argument("--api-key", help="API key (default: AICR_API_KEY or OPENAI_API_KEY)")
    parser.add_argument("--timeout", type=int, default=60, help="API timeout in seconds (default: 60)")
    parser.add_argument("--format", choices=["text", "json"], default="text", help="Output format (default: text)")


def cmd_review(args: argparse.Namespace) -> int:
    code = _read_file(args.path)
    context = None
    diff = None
    if args.with_diff:
        try:
            diff_result = get_working_diff(path=args.path)
            diff = diff_result.diff or None
        except GitError:
            diff = None  # Not a git repo or git unavailable; review the file alone.
    if args.context:
        context = _read_file(args.context)
    result = review_code(
        filename=args.path,
        code=code,
        diff=diff,
        context=context,
        api_key=args.api_key,
        base_url=args.base_url,
        model=args.model,
        timeout=args.timeout,
    )
    _print_result(result, args.path, args.format)
    return 1 if result.verdict == "request_changes" else 0


def cmd_diff(args: argparse.Namespace) -> int:
    try:
        if args.base:
            diff_result = get_diff(base=args.base, path=args.path)
        elif args.staged:
            diff_result = get_diff(staged=True, path=args.path)
        else:
            diff_result = get_working_diff(path=args.path)
    except GitError as exc:
        raise ReviewError(str(exc)) from exc

    if not diff_result.diff:
        print("No changes found to review.")
        return 0

    # For diff reviews, also include current file contents for changed files when a single path is given.
    code = ""
    filename = args.path or f"git diff ({diff_result.source})"
    if args.path:
        try:
            code = _read_file(args.path)
        except ReviewError:
            code = ""

    result = review_code(
        filename=filename,
        code=code,
        diff=diff_result.diff,
        api_key=args.api_key,
        base_url=args.base_url,
        model=args.model,
        timeout=args.timeout,
    )
    _print_result(result, filename, args.format)
    return 1 if result.verdict == "request_changes" else 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .webui import serve

    serve(
        host=args.host,
        port=args.port,
        model=args.model,
        base_url=args.base_url,
        api_key=args.api_key,
        timeout=args.timeout,
        open_browser=args.open,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aicr",
        description="AI Code Review Agent - automatically review code for bugs, mistakes, and risky changes.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_review = sub.add_parser("review", help="Review a source file")
    p_review.add_argument("path", help="Path to the source file to review")
    p_review.add_argument("--with-diff", action="store_true", help="Include the file's current git diff for change-aware review")
    p_review.add_argument("--context", help="Optional path to extra context (e.g., related file)")
    _add_common_options(p_review)
    p_review.set_defaults(func=cmd_review)

    p_diff = sub.add_parser("diff", help="Review git changes (unstaged by default, falls back to staged)")
    p_diff.add_argument("--staged", action="store_true", help="Review staged changes only")
    p_diff.add_argument("--base", help="Review this ref's merge-base to HEAD (e.g. origin/main); for CI pull requests")
    p_diff.add_argument("--path", help="Limit diff review to a specific file")
    _add_common_options(p_diff)
    p_diff.set_defaults(func=cmd_diff)

    p_serve = sub.add_parser("serve", help="Start a local web UI for reviews")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8765, help="Port, 0 picks a free one (default: 8765)")
    p_serve.add_argument("--open", action="store_true", help="Open the browser after starting")
    p_serve.add_argument("--model", help="Model name (default: AICR_MODEL or gpt-4o-mini)")
    p_serve.add_argument("--base-url", help="API base URL (default: AICR_BASE_URL or https://api.openai.com/v1)")
    p_serve.add_argument("--api-key", help="API key (default: AICR_API_KEY or OPENAI_API_KEY)")
    p_serve.add_argument("--timeout", type=int, default=60, help="API timeout in seconds (default: 60)")
    p_serve.set_defaults(func=cmd_serve)

    return parser


def _safe_console() -> None:
    """Avoid UnicodeEncodeError on legacy Windows code pages (e.g. cp1252)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _safe_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ReviewError, GitError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
