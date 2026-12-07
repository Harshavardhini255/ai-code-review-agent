"""The three review strategies and the harness that compares them.

- diff:   the patch only, which is what the original tool did (and what most
          hosted reviewers do by default).
- full:   the entire project source, which is thorough and expensive.
- smart:  the patch plus the changed functions and their callers, found with
          AST and a call graph.

The comparison exists to make the trade-off measurable: findings, whether a
caller bug was caught, prompt tokens, and wall-clock seconds.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter

from .budget import (
    content_token_budget,
    estimate_prompt_tokens,
    plan_diff_chunks,
    prompt_budget,
    trim_to_tokens,
)
from .impact import Impact, analyze_diff, estimate_tokens, impact_context, iter_python_files
from .reviewer import ReviewError, ReviewResult, _get_config, review_code

MODES = ("diff", "full", "smart")
FULL_BUDGET = 180_000


def full_codebase_context(root: str | Path = ".", *, budget: int = FULL_BUDGET) -> str:
    """Concatenate the project source, capped so the request still fits."""
    base = Path(root)
    pieces: list[str] = []
    size = 0
    truncated = False
    for path in iter_python_files(base):
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        block = f"\n### {path.relative_to(base).as_posix()}\n```python\n{source}\n```"
        if size + len(block) > budget:
            truncated = True
            break
        pieces.append(block)
        size += len(block)
    header = "# Full codebase context"
    if truncated:
        header += "\n(truncated at the context budget; some files are missing)"
    return header + "\n" + "".join(pieces)


def build_context(
    mode: str,
    *,
    diff: str,
    root: str | Path = ".",
    impact: Impact | None = None,
) -> str | None:
    """Return the extra context a mode sends, or None for diff-only."""
    if mode == "diff":
        return None
    if mode == "smart":
        report = impact if impact is not None else analyze_diff(diff, root=root)
        return impact_context(report) or None
    if mode == "full":
        return full_codebase_context(root)
    raise ValueError(f"Unknown review mode: {mode!r}. Pick one of {', '.join(MODES)}.")


def merge_results(results: list[ReviewResult], *, chunks: int, truncated: bool) -> ReviewResult:
    """Combine per-chunk reviews, dropping duplicate findings."""
    findings = []
    seen: set[tuple[str, str]] = set()
    for result in results:
        for finding in result.findings:
            key = (finding.location.strip().lower(), finding.issue.strip().lower())
            if key in seen:
                continue
            seen.add(key)
            findings.append(finding)

    summaries: list[str] = []
    for result in results:
        summary = (result.summary or "").strip()
        if summary and summary not in summaries:
            summaries.append(summary)
    summary = " ".join(summaries)
    if chunks > 1:
        summary = f"Reviewed in {chunks} chunks to fit the model limit. {summary}".strip()

    verdicts = {result.verdict for result in results}
    if "request_changes" in verdicts:
        verdict = "request_changes"
    elif "comment" in verdicts:
        verdict = "comment"
    elif "approve" in verdicts:
        verdict = "approve"
    else:
        verdict = "comment"

    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "estimated": False}
    for result in results:
        current = result.usage or {}
        for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
            usage[field] += int(current.get(field) or 0)
        usage["estimated"] = usage["estimated"] or bool(current.get("estimated"))

    raw = {
        "summary": summary,
        "verdict": verdict,
        "findings": [
            {
                "severity": finding.severity,
                "category": finding.category,
                "location": finding.location,
                "issue": finding.issue,
                "evidence": finding.evidence,
                "suggestion": finding.suggestion,
            }
            for finding in findings
        ],
        "usage": usage,
        "chunks": chunks,
        "truncated": truncated,
    }
    return ReviewResult(
        summary=summary,
        findings=findings,
        verdict=verdict,
        raw=raw,
        usage=usage,
        chunks=chunks,
        truncated=truncated,
    )


def review_mode(
    *,
    mode: str,
    diff: str,
    root: str | Path = ".",
    filename: str = "git diff",
    code: str = "",
    impact: Impact | None = None,
    prompt_tokens: int | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    timeout: int = 60,
) -> ReviewResult:
    """Review a diff in one mode, splitting it when the prompt would be too large.

    Small diffs take exactly one model call, same as before. Large diffs are
    split by file (then by hunk), each chunk gets its own impact context, and
    the findings are merged. `AICR_MAX_PROMPT_TOKENS` controls the budget.
    """
    if mode not in MODES:
        raise ValueError(f"Unknown review mode: {mode!r}. Pick one of {', '.join(MODES)}.")

    key, url, chosen_model = _get_config(api_key, base_url, model)
    token_budget = prompt_budget(prompt_tokens)
    content_budget = content_token_budget(token_budget, filename)

    report = impact
    if mode != "diff" and report is None:
        report = analyze_diff(diff, root=root)

    # Smart/full need room for caller and project context; diff-only can spend
    # almost the whole content budget on the patch.
    diff_share = 1.0 if mode == "diff" else 0.5
    plan = plan_diff_chunks(diff, max(300, int(content_budget * diff_share)))
    truncated = plan.truncated

    results: list[ReviewResult] = []
    failures: list[str] = []
    context_chars = 0
    current_code = code
    if code and len(plan.chunks) > 1:
        # Repeating a whole file in every chunk would cost more than the chunks
        # save; the per-chunk diff still shows every change.
        current_code = ""
        truncated = True

    for index, chunk in enumerate(plan.chunks, start=1):
        chunk_impact = report
        if mode != "diff" and len(plan.chunks) > 1:
            chunk_impact = analyze_diff(chunk, root=root)
        context = build_context(mode, diff=chunk, root=root, impact=chunk_impact)

        if context:
            remaining = content_budget - estimate_tokens(chunk)
            context, context_truncated = trim_to_tokens(
                context, max(200, remaining), marker="context"
            )
            truncated = truncated or context_truncated
            context_chars += len(context)

        if current_code:
            remaining = (
                content_budget
                - estimate_tokens(chunk)
                - estimate_tokens(context or "")
            )
            current_code, code_truncated = trim_to_tokens(
                current_code, max(200, remaining), marker="file"
            )
            truncated = truncated or code_truncated

        # Last guard: a single huge hunk may still exceed the estimate. Trim the
        # patch rather than let the provider reject the request outright.
        if estimate_prompt_tokens(filename=filename, diff=chunk, context=context, code=current_code) > token_budget:
            allowed = max(
                300,
                content_budget - estimate_tokens(context or "") - estimate_tokens(current_code),
            )
            chunk, diff_truncated = trim_to_tokens(chunk, allowed, marker="diff")
            truncated = truncated or diff_truncated

        try:
            results.append(
                review_code(
                    filename=filename,
                    code=current_code,
                    diff=chunk,
                    context=context,
                    api_key=key,
                    base_url=url,
                    model=chosen_model,
                    timeout=timeout,
                )
            )
        except ReviewError as exc:
            failures.append(f"chunk {index}/{len(plan.chunks)}: {exc}")

    if not results:
        detail = "; ".join(failures) or "no chunks were produced"
        raise ReviewError(f"Could not review the diff in any chunk: {detail}")

    merged = merge_results(results, chunks=len(plan.chunks), truncated=truncated)
    merged.usage = merged.usage or {}
    merged.usage["chunks"] = len(plan.chunks)
    merged.usage["prompt_budget"] = token_budget
    merged.usage["truncated"] = truncated
    merged.usage["context_chars"] = context_chars
    if failures:
        merged.usage["failed_chunks"] = len(failures)
        merged.usage["errors"] = failures
        merged.truncated = True
        merged.raw["truncated"] = True
        merged.raw["errors"] = failures
        merged.summary = (
            f"{len(failures)} of {len(plan.chunks)} chunks could not be reviewed. "
            + merged.summary
        ).strip()
    return merged


def caller_bug_caught(impact: Impact, result: ReviewResult) -> bool:
    """Did the review point at a caller file, not just at the diff?

    A caller file is never part of the diff, so a finding located there can
    only come from the impact context. Text-only mentions of "caller" are
    deliberately ignored: a diff-only review can speculate about callers.
    """
    if not impact.callers:
        return False
    paths = {caller.path.lower() for caller in impact.callers}
    for finding in result.findings:
        location = finding.location.lower().replace("\\", "/")
        if any(path and path in location for path in paths):
            return True
    return False


@dataclass
class ModeReport:
    mode: str
    verdict: str
    findings: int
    high: int
    caller_bug: bool
    prompt_tokens: int
    total_tokens: int
    estimated: bool
    seconds: float
    context_chars: int
    locations: list[str] = field(default_factory=list)
    chunks: int = 1
    truncated: bool = False


def run_comparison(
    *,
    diff: str,
    root: str | Path = ".",
    modes: tuple[str, ...] | list[str] = MODES,
    filename: str = "git diff",
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    timeout: int = 60,
    impact: Impact | None = None,
    prompt_tokens: int | None = None,
) -> list[ModeReport]:
    """Run the same diff through each mode and collect the metrics."""
    report = impact if impact is not None else analyze_diff(diff, root=root)
    rows: list[ModeReport] = []
    for mode in modes:
        started = perf_counter()
        result = review_mode(
            mode=mode,
            diff=diff,
            root=root,
            filename=filename,
            impact=report,
            prompt_tokens=prompt_tokens,
            api_key=api_key,
            base_url=base_url,
            model=model,
            timeout=timeout,
        )
        seconds = perf_counter() - started
        usage = result.usage or {}
        rows.append(
            ModeReport(
                mode=mode,
                verdict=result.verdict,
                findings=len(result.findings),
                high=sum(1 for finding in result.findings if finding.severity == "high"),
                caller_bug=caller_bug_caught(report, result),
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                total_tokens=int(usage.get("total_tokens") or 0),
                estimated=bool(usage.get("estimated")),
                seconds=round(seconds, 2),
                context_chars=int(usage.get("context_chars") or 0),
                locations=[finding.location for finding in result.findings],
                chunks=int(usage.get("chunks") or 1),
                truncated=bool(usage.get("truncated")),
            )
        )
    return rows


def format_comparison(rows: list[ModeReport]) -> str:
    if not rows:
        return "No modes ran."
    header = f"{'mode':<6} {'findings':>8} {'high':>5} {'caller bug':>10} {'prompt tokens':>13} {'seconds':>8} {'context':>9}"
    lines = [header, "-" * len(header)]
    for row in rows:
        mark = "*" if row.estimated else ""
        lines.append(
            f"{row.mode:<6} {row.findings:>8} {row.high:>5} {('yes' if row.caller_bug else 'no'):>10} "
            f"{str(row.prompt_tokens) + mark:>13} {row.seconds:>8.2f} {row.context_chars:>9}"
        )
    lines.append("")
    lines.append("caller bug = a finding is located in a caller file, which is never part of the diff.")
    if any(row.estimated for row in rows):
        lines.append("* token count estimated from characters; the provider reported no usage.")
    return "\n".join(lines)


def comparison_payload(rows: list[ModeReport], *, model: str | None = None) -> dict:
    return {
        "model": model,
        "modes": [
            {
                "mode": row.mode,
                "verdict": row.verdict,
                "findings": row.findings,
                "high": row.high,
                "caller_bug": row.caller_bug,
                "prompt_tokens": row.prompt_tokens,
                "total_tokens": row.total_tokens,
                "estimated": row.estimated,
                "seconds": row.seconds,
                "context_chars": row.context_chars,
                "locations": row.locations,
                "chunks": row.chunks,
                "truncated": row.truncated,
            }
            for row in rows
        ],
    }


def context_token_estimate(text: str | None) -> int:
    return estimate_tokens(text or "")
