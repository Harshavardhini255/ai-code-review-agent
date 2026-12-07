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

from .impact import Impact, analyze_diff, estimate_tokens, impact_context, iter_python_files
from .reviewer import ReviewResult, review_code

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
) -> list[ModeReport]:
    """Run the same diff through each mode and collect the metrics."""
    report = impact if impact is not None else analyze_diff(diff, root=root)
    rows: list[ModeReport] = []
    for mode in modes:
        context = build_context(mode, diff=diff, root=root, impact=report)
        started = perf_counter()
        result = review_code(
            filename=filename,
            diff=diff,
            context=context,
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
                context_chars=len(context or ""),
                locations=[finding.location for finding in result.findings],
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
            }
            for row in rows
        ],
    }


def context_token_estimate(text: str | None) -> int:
    return estimate_tokens(text or "")
