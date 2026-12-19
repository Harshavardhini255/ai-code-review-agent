from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .git_utils import GitError, get_diff, get_repo_root, get_working_diff
from .impact import analyze_diff, estimate_tokens, impact_context
from .modes import (
    MODES,
    comparison_payload,
    format_comparison,
    full_codebase_context,
    review_mode,
    run_comparison,
)
from .reviewer import ReviewError, ReviewResult, review_code
from .toolbox import fetch_pr_diff, post_pr_comment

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


def _load_diff(args: argparse.Namespace) -> tuple[str, str]:
    """Return the diff to analyse and a label for where it came from."""
    diff_file = getattr(args, "diff_file", None)
    if diff_file:
        try:
            return Path(diff_file).read_text(encoding="utf-8", errors="replace"), str(diff_file)
        except OSError as exc:
            raise ReviewError(f"Could not read {diff_file}: {exc}") from exc

    path = getattr(args, "path", None)
    if getattr(args, "base", None):
        result = get_diff(base=args.base, path=path)
        return result.diff, f"{args.base}...HEAD"
    if getattr(args, "staged", False):
        result = get_diff(staged=True, path=path)
        return result.diff, "staged"
    result = get_working_diff(path=path)
    return result.diff, result.source


def _analysis_root(args: argparse.Namespace) -> str:
    return getattr(args, "root", None) or get_repo_root() or str(Path.cwd())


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
        if f.corrected_code:
            lines.append("   Corrected code:")
            for code_line in f.corrected_code.splitlines():
                lines.append(f"     {code_line}")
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


def _format_markdown(result: ReviewResult, target: str) -> str:
    lines = [f"## aicr review: {target}", ""]
    lines.append(f"Verdict: {result.verdict.replace('_', ' ')}")
    lines.append("")
    lines.append(result.summary or "(no summary)")
    lines.append("")
    if not result.findings:
        lines.append("No issues found.")
        return "\n".join(lines)
    findings = sorted(result.findings, key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.category))
    for finding in findings:
        lines.append(f"- **[{finding.severity.upper()}]** `{finding.location}` - {finding.issue}")
        if finding.evidence:
            lines.append(f"  - Evidence: {finding.evidence}")
        if finding.suggestion:
            lines.append(f"  - Suggestion: {finding.suggestion}")
        if finding.corrected_code:
            lines.append("  - Corrected code:")
            lines.append("    ```python")
            for code_line in finding.corrected_code.splitlines():
                lines.append(f"    {code_line}")
            lines.append("    ```")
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

    mode = getattr(args, "mode", "smart")
    root = _analysis_root(args)
    impact = analyze_diff(diff_result.diff, root=root) if mode != "diff" else None

    # For diff reviews, also include current file contents for changed files when a single path is given.
    code = ""
    filename = args.path or f"git diff ({diff_result.source})"
    if args.path:
        try:
            code = _read_file(args.path)
        except ReviewError:
            code = ""

    result = review_mode(
        mode=mode,
        diff=diff_result.diff,
        root=root,
        filename=filename,
        code=code,
        impact=impact,
        api_key=args.api_key,
        base_url=args.base_url,
        model=args.model,
        timeout=args.timeout,
    )
    _print_result(result, filename, args.format)
    chunks = int((result.usage or {}).get("chunks") or 1)
    if chunks > 1:
        suffix = " (some context trimmed)" if result.truncated else ""
        print(
            f"\nLarge diff: reviewed in {chunks} chunks to fit the model limit{suffix}.",
            file=sys.stderr,
        )
    if mode == "smart" and impact is not None and impact.callers and result.findings:
        print(
            f"\nImpact context: {len(impact.changed)} changed function(s), "
            f"{len(impact.callers)} caller(s) from {len(impact.files)} file(s).",
            file=sys.stderr,
        )
    return 1 if result.verdict == "request_changes" else 0


def cmd_review_pr(args: argparse.Namespace) -> int:
    """Review a GitHub pull request from its URL."""
    try:
        diff, source = fetch_pr_diff(args.pr_url)
    except ValueError as exc:
        raise ReviewError(str(exc)) from exc
    if not diff.strip():
        print("No changes found in this pull request.")
        return 0

    mode = getattr(args, "mode", "smart")
    root = _analysis_root(args)
    impact = analyze_diff(diff, root=root) if mode != "diff" else None
    filename = f"PR {args.pr_url}"

    result = review_mode(
        mode=mode,
        diff=diff,
        root=root,
        filename=filename,
        code="",
        impact=impact,
        api_key=args.api_key,
        base_url=args.base_url,
        model=args.model,
        timeout=args.timeout,
    )
    _print_result(result, source, args.format)
    chunks = int((result.usage or {}).get("chunks") or 1)
    if chunks > 1:
        suffix = " (some context trimmed)" if result.truncated else ""
        print(
            f"\nLarge diff: reviewed in {chunks} chunks to fit the model limit{suffix}.",
            file=sys.stderr,
        )
    if mode == "smart" and impact is not None and impact.callers and result.findings:
        print(
            f"\nImpact context: {len(impact.changed)} changed function(s), "
            f"{len(impact.callers)} caller(s) from {len(impact.files)} file(s).",
            file=sys.stderr,
        )
    if getattr(args, "post_comment", False):
        try:
            posted = post_pr_comment(args.pr_url, _format_markdown(result, args.pr_url))
        except ValueError as exc:
            raise ReviewError(str(exc)) from exc
        print(f"\nPosted review comment: {posted.get('url') or posted['api_url']}")
    return 1 if result.verdict == "request_changes" else 0


def _format_impact(impact, *, context_tokens: int, full_tokens: int, diff_tokens: int) -> str:
    lines = ["IMPACT ANALYSIS", "=" * 72]
    if impact.changed:
        lines.append(f"Changed functions ({len(impact.changed)}):")
        for function in impact.changed:
            lines.append(f"  {function.name:<32} {function.path}:{function.start}-{function.end}")
    else:
        lines.append("No changed Python functions found in this diff.")

    lines.append("")
    if impact.callers:
        lines.append(f"Impacted callers ({len(impact.callers)}):")
        for caller in impact.callers:
            lines.append(f"  {caller.path}:{caller.line:<5} {caller.function} -> {caller.target}")
    else:
        lines.append("No callers of the changed functions found in the project.")

    lines.append("")
    lines.append(f"Files pulled into context: {', '.join(impact.files) or 'none'}")
    lines.append(f"Patch: ~{diff_tokens:,} tokens")
    lines.append(f"Smart context: ~{context_tokens:,} tokens (prompt ~{diff_tokens + context_tokens:,})")
    lines.append(f"Full codebase: ~{full_tokens:,} tokens (prompt ~{diff_tokens + full_tokens:,})")
    if impact.truncated:
        lines.append("Caller list truncated at the limit.")
    return "\n".join(lines)


def cmd_impact(args: argparse.Namespace) -> int:
    try:
        diff, source = _load_diff(args)
    except GitError as exc:
        raise ReviewError(str(exc)) from exc
    if not diff.strip():
        print("No changes found to analyze.")
        return 0

    root = _analysis_root(args)
    impact = analyze_diff(diff, root=root, depth=args.depth)
    context = impact_context(impact)
    context_tokens = estimate_tokens(context)
    full_tokens = estimate_tokens(full_codebase_context(root))
    diff_tokens = estimate_tokens(diff)

    if args.format == "json":
        payload = {
            "source": source,
            "root": root,
            "changed": [
                {
                    "path": f.path,
                    "function": f.name,
                    "start": f.start,
                    "end": f.end,
                    "location": f.location,
                    "added": f.added,
                }
                for f in impact.changed
            ],
            "callers": [
                {
                    "path": c.path,
                    "function": c.function,
                    "target": c.target,
                    "call_line": c.line,
                    "location": c.location,
                }
                for c in impact.callers
            ],
            "files": impact.files,
            "truncated": impact.truncated,
            "diff_tokens": diff_tokens,
            "context_tokens": context_tokens,
            "context_chars": len(context),
            "smart_prompt_tokens": diff_tokens + context_tokens,
            "full_codebase_tokens": full_tokens,
            "full_prompt_tokens": diff_tokens + full_tokens,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            _format_impact(
                impact,
                context_tokens=context_tokens,
                full_tokens=full_tokens,
                diff_tokens=diff_tokens,
            )
        )
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    try:
        diff, source = _load_diff(args)
    except GitError as exc:
        raise ReviewError(str(exc)) from exc
    if not diff.strip():
        print("No changes found to compare.")
        return 0

    modes = [item.strip().lower() for item in args.modes.split(",") if item.strip()]
    unknown = [mode for mode in modes if mode not in MODES]
    if unknown:
        raise ReviewError(f"Unknown mode(s): {', '.join(unknown)}. Choose from {', '.join(MODES)}.")

    root = _analysis_root(args)
    impact = analyze_diff(diff, root=root)
    rows = run_comparison(
        diff=diff,
        root=root,
        modes=modes,
        filename=args.path or f"git diff ({source})",
        api_key=args.api_key,
        base_url=args.base_url,
        model=args.model,
        timeout=args.timeout,
        impact=impact,
    )

    if args.format == "json":
        print(json.dumps(comparison_payload(rows, model=args.model), indent=2, ensure_ascii=False))
    else:
        print(f"Analyzed {len(impact.changed)} changed function(s) and {len(impact.callers)} caller(s).")
        if not impact.changed:
            print("No changed Python functions found, so 'smart' falls back to the diff.")
        print()
        print(format_comparison(rows))
    return 0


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


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import main as mcp_main

    try:
        return mcp_main(["--transport", args.transport])
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        raise ReviewError(str(exc.code)) from exc


def cmd_agent(args: argparse.Namespace) -> int:
    from .tool_agent import run_tool_agent

    try:
        payload = run_tool_agent(
            args.prompt,
            root=args.root,
            base=args.base,
            max_steps=args.max_steps,
            api_key=args.api_key,
            base_url=args.base_url,
            model=args.model,
            timeout=args.timeout,
        )
    except ValueError as exc:
        raise ReviewError(str(exc)) from exc

    if args.format == "json":
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for step in payload["steps"]:
            mark = "ok" if step["ok"] else "error"
            print(f"[tool] {step['tool']}: {mark}", file=sys.stderr)
        print(payload["answer"])
    return 0


def cmd_adk(args: argparse.Namespace) -> int:
    from .agent import run_once

    try:
        print(run_once(args.prompt, model=args.agent_model))
    except RuntimeError as exc:
        raise ReviewError(str(exc)) from exc
    except Exception as exc:
        raise ReviewError(f"ADK agent failed: {exc}") from exc
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    from .toolbox import tool_schemas

    print(json.dumps(tool_schemas(), indent=2, ensure_ascii=False))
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
    p_diff.add_argument(
        "--mode",
        choices=["diff", "smart", "full"],
        default="smart",
        help="Context strategy: diff only, smart (diff + changed functions + callers), or the whole codebase (default: smart)",
    )
    p_diff.add_argument("--root", help="Project root for impact analysis (default: git top level)")
    _add_common_options(p_diff)
    p_diff.set_defaults(func=cmd_diff)

    p_review_pr = sub.add_parser("review-pr", help="Review a GitHub pull request by URL")
    p_review_pr.add_argument("pr_url", help="GitHub PR URL, e.g. https://github.com/owner/repo/pull/123")
    p_review_pr.add_argument(
        "--mode",
        choices=["diff", "smart", "full"],
        default="smart",
        help="Context strategy (default: smart)",
    )
    p_review_pr.add_argument("--root", help="Project root for impact analysis (default: git top level)")
    p_review_pr.add_argument(
        "--post-comment",
        action="store_true",
        help="Post the review as a GitHub PR comment (needs GITHUB_TOKEN or GH_TOKEN)",
    )
    _add_common_options(p_review_pr)
    p_review_pr.set_defaults(func=cmd_review_pr)

    p_impact = sub.add_parser("impact", help="Show changed functions and their callers without calling the API")
    p_impact.add_argument("--staged", action="store_true", help="Analyze staged changes only")
    p_impact.add_argument("--base", help="Analyze from this ref's merge-base to HEAD")
    p_impact.add_argument("--path", help="Limit analysis to a specific file")
    p_impact.add_argument("--diff-file", help="Analyze a saved diff/patch instead of running git")
    p_impact.add_argument("--root", help="Project root to scan for callers (default: git top level)")
    p_impact.add_argument("--depth", type=int, default=1, help="Caller hops to follow (default: 1)")
    p_impact.add_argument("--format", choices=["text", "json"], default="text", help="Output format (default: text)")
    p_impact.set_defaults(func=cmd_impact)

    p_compare = sub.add_parser("compare", help="Compare diff-only, full-codebase and smart-context reviews")
    p_compare.add_argument("--staged", action="store_true", help="Compare on staged changes only")
    p_compare.add_argument("--base", help="Compare from this ref's merge-base to HEAD")
    p_compare.add_argument("--path", help="Limit the comparison to a specific file")
    p_compare.add_argument("--diff-file", help="Compare on a saved diff/patch instead of running git")
    p_compare.add_argument("--root", help="Project root to scan for callers (default: git top level)")
    p_compare.add_argument("--modes", default=",".join(MODES), help=f"Comma-separated modes (default: {','.join(MODES)})")
    _add_common_options(p_compare)
    p_compare.set_defaults(func=cmd_compare)

    p_serve = sub.add_parser("serve", help="Start a local web UI for reviews")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8765, help="Port, 0 picks a free one (default: 8765)")
    p_serve.add_argument("--open", action="store_true", help="Open the browser after starting")
    p_serve.add_argument("--model", help="Model name (default: AICR_MODEL or gpt-4o-mini)")
    p_serve.add_argument("--base-url", help="API base URL (default: AICR_BASE_URL or https://api.openai.com/v1)")
    p_serve.add_argument("--api-key", help="API key (default: AICR_API_KEY or OPENAI_API_KEY)")
    p_serve.add_argument("--timeout", type=int, default=60, help="API timeout in seconds (default: 60)")
    p_serve.set_defaults(func=cmd_serve)

    p_mcp = sub.add_parser("mcp", help="Run the Model Context Protocol server (stdio by default)")
    p_mcp.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="MCP transport (default: stdio)",
    )
    p_mcp.set_defaults(func=cmd_mcp)

    p_agent = sub.add_parser("agent", help="Run the tool-calling review agent once")
    p_agent.add_argument("prompt", help="What the agent should review or explain")
    p_agent.add_argument("--root", default=".", help="Project root for the tools (default: .)")
    p_agent.add_argument("--base", default="", help="Git ref to review, e.g. HEAD~1 or origin/main")
    p_agent.add_argument("--max-steps", type=int, default=6, help="Tool-calling steps before stopping (default: 6)")
    p_agent.add_argument("--model", help="Model name (default: AICR_MODEL or gpt-4o-mini)")
    p_agent.add_argument("--base-url", help="API base URL (default: AICR_BASE_URL or OpenAI)")
    p_agent.add_argument("--api-key", help="API key (default: AICR_API_KEY or OPENAI_API_KEY)")
    p_agent.add_argument("--timeout", type=int, default=60, help="API timeout in seconds (default: 60)")
    p_agent.add_argument("--format", choices=["text", "json"], default="text", help="Output format (default: text)")
    p_agent.set_defaults(func=cmd_agent)

    p_adk = sub.add_parser("adk", help="Run the Google ADK review agent once (needs the adk extra)")
    p_adk.add_argument("prompt", help="What the agent should review or explain")
    p_adk.add_argument("--agent-model", help="ADK/LiteLLM model (default: AICR_ADK_MODEL or the aicr config)")
    p_adk.set_defaults(func=cmd_adk)

    p_tools = sub.add_parser("tools", help="Print the agent toolbox schemas as JSON")
    p_tools.set_defaults(func=cmd_tools)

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
