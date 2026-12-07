from pathlib import Path

from ai_code_review_agent.impact import analyze_diff
from ai_code_review_agent.modes import (
    ModeReport,
    build_context,
    caller_bug_caught,
    format_comparison,
    full_codebase_context,
)
from ai_code_review_agent.reviewer import ReviewResult

FIXTURE = Path(__file__).resolve().parent.parent / "examples" / "impact_case"


def _impact():
    diff = (FIXTURE / "change.diff").read_text(encoding="utf-8")
    return analyze_diff(diff, root=FIXTURE)


def test_diff_mode_sends_no_extra_context():
    diff = (FIXTURE / "change.diff").read_text(encoding="utf-8")
    assert build_context("diff", diff=diff, root=FIXTURE) is None


def test_smart_mode_sends_changed_function_and_caller():
    diff = (FIXTURE / "change.diff").read_text(encoding="utf-8")
    context = build_context("smart", diff=diff, root=FIXTURE)
    assert "display_name" in context
    assert "greet" in context
    assert "caller.py" in context


def test_full_mode_lists_project_files():
    context = full_codebase_context(FIXTURE)
    assert context.startswith("# Full codebase context")
    assert "### caller.py" in context
    assert "### service.py" in context


def test_full_mode_respects_budget():
    context = full_codebase_context(FIXTURE, budget=50)
    assert "truncated" in context


def test_unknown_mode_is_rejected():
    try:
        build_context("everything", diff="", root=FIXTURE)
    except ValueError as exc:
        assert "Unknown review mode" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def _result(location: str, issue: str) -> ReviewResult:
    return ReviewResult.from_dict(
        {
            "summary": "s",
            "verdict": "request_changes",
            "findings": [
                {
                    "severity": "high",
                    "category": "bug",
                    "location": location,
                    "issue": issue,
                    "evidence": "",
                    "suggestion": "",
                }
            ],
        }
    )


def test_caller_bug_is_detected_from_location():
    assert caller_bug_caught(_impact(), _result("caller.py:5", "concatenates None"))


def test_caller_bug_is_detected_from_absolute_location():
    assert caller_bug_caught(_impact(), _result(r"examples\impact_case\caller.py:5", "concatenates None"))


def test_mentioning_a_caller_without_its_location_does_not_count():
    # A diff-only review can speculate about callers; only a finding placed in
    # a caller file proves the caller was actually sent as context.
    assert not caller_bug_caught(_impact(), _result("general", "greet will crash when display_name returns None"))


def test_diff_only_finding_is_not_a_caller_bug():
    assert not caller_bug_caught(_impact(), _result("service.py:2", "docstring typo"))


def test_no_callers_means_no_caller_bug():
    impact = _impact()
    impact.callers = []
    assert not caller_bug_caught(impact, _result("caller.py:5", "anything"))


def test_format_comparison_marks_modes_and_caller_bug():
    rows = [
        ModeReport("diff", "comment", 1, 0, False, 400, 410, False, 1.2, 0),
        ModeReport("smart", "request_changes", 2, 1, True, 1500, 1520, True, 1.9, 900),
    ]
    text = format_comparison(rows)
    assert "caller bug" in text
    assert "smart" in text
    assert "yes" in text
    assert "* token count estimated" in text
