"""Score the reviewer against cases with known answers.

Usage:
    python evals/run_eval.py
    python evals/run_eval.py --model openai/gpt-oss-120b
    python evals/run_eval.py --name empty-division --name sql-injection

Exit code 1 means the run scored below the thresholds, which is what CI uses to
catch a prompt regression.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ai_code_review_agent.cli import _safe_console  # noqa: E402
from ai_code_review_agent.reviewer import ReviewError, ReviewResult, review_code  # noqa: E402
from cases import CASES  # noqa: E402


def _text(result: ReviewResult) -> str:
    parts = [result.summary]
    for finding in result.findings:
        parts.extend([finding.issue, finding.evidence, finding.suggestion, finding.category])
    return " ".join(parts).lower()


def score_case(case: dict, result: ReviewResult) -> dict:
    """Decide whether a result matches the expected answer for one case."""
    haystack = _text(result)
    matched = [phrase for phrase in case["expect"] if phrase.lower() in haystack]
    findings = [f"[{f.severity}] {f.issue}" for f in result.findings]

    if case["kind"] == "clean":
        return {
            "name": case["name"],
            "kind": "clean",
            "hit": not result.findings,
            "findings": findings,
            "detail": "clean" if not result.findings else f"{len(result.findings)} reported",
        }

    return {
        "name": case["name"],
        "kind": "bug",
        "hit": bool(result.findings) and (bool(matched) or not case["expect"]),
        "findings": findings,
        "detail": ", ".join(matched) if matched else (findings[0] if findings else "nothing reported"),
    }


def run_case(case: dict, args: argparse.Namespace) -> dict:
    if args.delay:
        time.sleep(args.delay)
    try:
        result = review_code(
            filename=case["filename"],
            code=case["code"],
            api_key=args.api_key,
            base_url=args.base_url,
            model=args.model,
            timeout=args.timeout,
        )
    except ReviewError as exc:
        return {
            "name": case["name"],
            "kind": case["kind"],
            "hit": False,
            "findings": [],
            "detail": f"error: {exc}",
        }
    return score_case(case, result)


def summarize(scores: list[dict]) -> dict:
    bugs = [s for s in scores if s["kind"] == "bug"]
    clean = [s for s in scores if s["kind"] == "clean"]
    bug_hits = sum(1 for s in bugs if s["hit"])
    clean_hits = sum(1 for s in clean if s["hit"])
    return {
        "recall": bug_hits / len(bugs) if bugs else 1.0,
        "bugs": (bug_hits, len(bugs)),
        "false_positive_rate": (len(clean) - clean_hits) / len(clean) if clean else 0.0,
        "clean": (clean_hits, len(clean)),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score aicr against known cases.")
    parser.add_argument("--model", help="Model name (default: AICR_MODEL or gpt-4o-mini)")
    parser.add_argument("--base-url", help="API base URL")
    parser.add_argument("--api-key", help="API key")
    parser.add_argument("--timeout", type=int, default=90, help="Per-request timeout in seconds")
    parser.add_argument("--name", action="append", help="Only run cases with this name (repeatable)")
    parser.add_argument("--workers", type=int, default=1, help="Parallel requests (default: 1; free tiers rate-limit quickly)")
    parser.add_argument("--delay", type=float, default=0.0, help="Seconds to sleep before each case (default: 0)")
    parser.add_argument("--min-recall", type=float, default=0.7, help="Fail below this recall (default: 0.7)")
    parser.add_argument("--max-fp", type=float, default=0.25, help="Fail above this false-positive rate (default: 0.25)")
    parser.add_argument("--json", action="store_true", help="Print machine-readable results")
    args = parser.parse_args(argv)
    _safe_console()

    cases = CASES
    if args.name:
        wanted = {name.lower() for name in args.name}
        cases = [case for case in cases if case["name"].lower() in wanted]
        if not cases:
            print(f"No cases matched {sorted(wanted)}", file=sys.stderr)
            return 2

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        scores = list(pool.map(lambda case: run_case(case, args), cases))

    summary = summarize(scores)

    if args.json:
        print(json.dumps({"summary": summary, "cases": scores}, indent=2, ensure_ascii=False))
    else:
        for score in scores:
            mark = "ok  " if score["hit"] else "miss"
            print(f"{mark}  {score['name']:<20} {score['kind']:<5}  {score['detail']}")
        print()
        bug_hits, bug_total = summary["bugs"]
        clean_hits, clean_total = summary["clean"]
        print(f"recall            {bug_hits}/{bug_total}  {summary['recall']:.0%}")
        print(f"clean files kept  {clean_hits}/{clean_total}  {1 - summary['false_positive_rate']:.0%}")
        print(f"false positives   {clean_total - clean_hits}/{clean_total}  {summary['false_positive_rate']:.0%}")

    failed = summary["recall"] < args.min_recall or summary["false_positive_rate"] > args.max_fp
    if failed:
        print(
            f"\nbelow threshold: recall {summary['recall']:.0%} (min {args.min_recall:.0%}), "
            f"false positives {summary['false_positive_rate']:.0%} (max {args.max_fp:.0%})",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
