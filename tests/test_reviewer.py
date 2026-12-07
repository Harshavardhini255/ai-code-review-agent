import json

from ai_code_review_agent.prompts import build_user_prompt
from ai_code_review_agent.reviewer import ReviewResult, _extract_json, suggested_delay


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
