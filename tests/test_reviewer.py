import json

from ai_code_review_agent.prompts import SYSTEM_PROMPT, build_user_prompt
from ai_code_review_agent.reviewer import (
    Finding,
    ReviewResult,
    _extract_json,
    dedupe_findings,
    suggested_delay,
)


def test_build_user_prompt_includes_code_and_diff():
    prompt = build_user_prompt(
        filename="app.py",
        code="print('hi')\n",
        diff="+print('hi')\n",
        context="called by main.py",
    )
    assert "Review target: app.py" in prompt
    assert "## Diff" in prompt
    assert "## Current code" in prompt
    assert "## Additional context" in prompt
    assert "print('hi')" in prompt


def test_system_prompt_covers_full_review_rubric():
    assert "senior AI code review engineer" in SYSTEM_PROMPT
    assert "Bug detection" in SYSTEM_PROMPT
    assert "Security analysis" in SYSTEM_PROMPT
    assert "Performance analysis" in SYSTEM_PROMPT
    assert "list membership checks inside loops" in SYSTEM_PROMPT
    assert "set or dictionary lookups" in SYSTEM_PROMPT
    assert "Big-O notation" in SYSTEM_PROMPT
    assert "Consider input size before assigning severity" in SYSTEM_PROMPT
    assert "Resource management" in SYSTEM_PROMPT
    assert "Code quality" in SYSTEM_PROMPT
    assert "high: critical security" in SYSTEM_PROMPT
    assert "Report each root cause once" in SYSTEM_PROMPT
    assert "corrected_code" in SYSTEM_PROMPT


def test_extract_json_plain():
    data = _extract_json('{"summary":"ok","findings":[],"verdict":"approve"}')
    assert data["verdict"] == "approve"
    assert data["findings"] == []


def test_extract_json_fenced():
    fenced = """```json
{"summary":"ok","findings":[],"verdict":"approve"}
```"""
    data = _extract_json(fenced)
    assert data["summary"] == "ok"


def test_suggested_delay_prefers_retry_after_header():
    assert suggested_delay("", 0, "4") == 4.0
    assert suggested_delay("", 0, "not-a-number") == 1.0


def test_suggested_delay_parses_provider_hint():
    detail = 'Rate limit reached ... Please try again in 3.2625s. Need more tokens?'
    assert round(suggested_delay(detail, 0), 4) == 3.5125


def test_suggested_delay_falls_back_to_backoff():
    assert suggested_delay("", 0) == 1.0
    assert suggested_delay("", 3) == 8.0
    assert suggested_delay("", 10) == 16.0


def test_review_result_from_dict():
    result = ReviewResult.from_dict(
        {
            "summary": "Found a bug.",
            "verdict": "request_changes",
            "findings": [
                {
                    "severity": "high",
                    "category": "bug",
                    "location": "app.py:10",
                    "issue": "Uses undefined variable.",
                    "evidence": "print(x)",
                    "suggestion": "Define x before use.",
                }
            ],
        }
    )
    assert result.verdict == "request_changes"
    assert len(result.findings) == 1
    assert result.findings[0].severity == "high"
    assert result.findings[0].location == "app.py:10"


def test_review_result_keeps_corrected_code():
    result = ReviewResult.from_dict(
        {
            "summary": "Leaked file handle.",
            "verdict": "request_changes",
            "findings": [
                {
                    "severity": "high",
                    "category": "resource",
                    "location": "app.py:3",
                    "issue": "File is never closed.",
                    "evidence": "f = open(path)",
                    "suggestion": "Use a with block.",
                    "corrected_code": "with open(path) as f:\n    return f.read()",
                }
            ],
        }
    )
    assert result.findings[0].corrected_code.startswith("with open")
    assert result.raw["findings"][0]["corrected_code"].startswith("with open")


def test_format_text_contains_key_fields():
    result = ReviewResult.from_dict(
        {
            "summary": "Missing null check.",
            "verdict": "request_changes",
            "findings": [
                {
                    "severity": "medium",
                    "category": "missing-condition",
                    "location": "service.py:42",
                    "issue": "No guard for None input.",
                    "evidence": "user.name",
                    "suggestion": "Check if user is None before access.",
                }
            ],
        }
    )
    # Import locally to avoid coupling test to private name in module API.
    from ai_code_review_agent.cli import _format_text as format_text

    text = format_text(result, "service.py")
    assert "AI CODE REVIEW REPORT" in text
    assert "REQUEST_CHANGES" in text
    assert "Missing null check." in text
    assert "service.py:42" in text
    assert "No guard for None input." in text


def _finding(
    *,
    severity: str = "high",
    category: str = "resource",
    location: str = "app.py:10",
    issue: str = "File is opened without being closed",
) -> Finding:
    return Finding(
        severity=severity,
        category=category,
        location=location,
        issue=issue,
        evidence="f = open(path)",
        suggestion="Use a with statement.",
    )


def test_dedupe_findings_merges_same_root_cause():
    findings = [
        _finding(issue="File is opened without being closed"),
        _finding(issue="File opened without being closed"),
    ]
    assert len(dedupe_findings(findings)) == 1


def test_dedupe_findings_merges_same_issue_on_another_line():
    findings = [
        _finding(location="db.py:10", issue="Database connection is never closed"),
        _finding(location="db.py:18", issue="Database connection is never closed"),
    ]
    assert len(dedupe_findings(findings)) == 1


def test_dedupe_findings_keeps_distinct_issues_in_the_same_file():
    findings = [
        _finding(issue="File is opened without being closed"),
        _finding(issue="Database connection is never closed"),
    ]
    assert len(dedupe_findings(findings)) == 2


def test_dedupe_findings_keeps_the_higher_severity():
    findings = [
        _finding(severity="medium"),
        _finding(severity="high"),
    ]
    deduped = dedupe_findings(findings)
    assert len(deduped) == 1
    assert deduped[0].severity == "high"


def test_review_result_dedupes_and_updates_raw_findings():
    result = ReviewResult.from_dict(
        {
            "summary": "Two reports of one leak.",
            "verdict": "request_changes",
            "findings": [
                {
                    "severity": "high",
                    "category": "resource",
                    "location": "app.py:10",
                    "issue": "File is opened without being closed",
                    "evidence": "f = open(path)",
                    "suggestion": "Use with.",
                },
                {
                    "severity": "high",
                    "category": "resource",
                    "location": "app.py:10",
                    "issue": "File opened without being closed",
                    "evidence": "f = open(path)",
                    "suggestion": "Use with.",
                },
            ],
        }
    )
    assert len(result.findings) == 1
    assert len(result.raw["findings"]) == 1
