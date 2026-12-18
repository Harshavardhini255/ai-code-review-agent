from pathlib import Path

from ai_code_review_agent import __version__
from ai_code_review_agent.impact import analyze_diff
from ai_code_review_agent.reviewer import ReviewResult
from ai_code_review_agent.webui import (
    MAX_CODE_CHARS,
    RateLimiter,
    append_history,
    build_impact_payload,
    build_report,
    read_history,
    render_page,
    request_is_local,
    validate_compare_payload,
    validate_impact_payload,
    validate_payload,
)


def test_render_page_fills_placeholders():
    page = render_page("openai/gpt-oss-120b", has_api_key=True, token="tok_123")
    assert "__MODEL__" not in page
    assert "__VERSION__" not in page
    assert "__NOTICE__" not in page
    assert "__TOKEN__" not in page
    assert "__LIMIT__" not in page
    assert "120000" in page
    assert "openai/gpt-oss-120b" in page
    assert __version__ in page
    assert "tok_123" in page
    assert 'id="filters"' in page
    assert 'id="copy"' in page
    assert 'id="run-impact"' in page
    assert 'id="run-compare"' in page
    assert 'id="history"' in page
    assert 'id="history-view"' in page
    assert 'id="root"' in page
    assert "No API key configured" not in page


def test_render_page_warns_without_key():
    page = render_page("gpt-4o-mini", has_api_key=False, token="t")
    assert "No API key configured" in page


def test_request_is_local_accepts_loopback():
    assert request_is_local("localhost:8765", None, "127.0.0.1")
    assert request_is_local("127.0.0.1:8765", "http://127.0.0.1:8765", "127.0.0.1")
    assert request_is_local("[::1]:8765", None, "::1")


def test_request_is_local_rejects_foreign_host():
    # DNS rebinding: request reaches 127.0.0.1 but claims another host name.
    assert not request_is_local("evil.example:8765", None, "127.0.0.1")
    assert not request_is_local("", None, "127.0.0.1")
    assert not request_is_local(None, None, "127.0.0.1")


def test_request_is_local_rejects_cross_site_origin():
    assert not request_is_local("127.0.0.1:8765", "http://evil.example", "127.0.0.1")
    assert not request_is_local("127.0.0.1:8765", "http://localhost:8765", "127.0.0.1")
    assert not request_is_local("localhost:8765", "null", "127.0.0.1")


def test_request_is_local_allows_lan_bind_when_origin_matches():
    assert request_is_local("192.168.1.5:8765", "http://192.168.1.5:8765", "0.0.0.0")
    assert not request_is_local("192.168.1.5:8765", "http://evil.example", "0.0.0.0")


def test_build_report_sorts_and_counts():
    result = ReviewResult.from_dict(
        {
            "summary": "Two problems.",
            "verdict": "request_changes",
            "findings": [
                {"severity": "low", "category": "style", "location": "a.py:3", "issue": "low one"},
                {"severity": "high", "category": "bug", "location": "a.py:9", "issue": "high one"},
                {"severity": "low", "category": "logic", "location": "a.py:12", "issue": "low two"},
            ],
        }
    )
    report = build_report(result, 1234)
    assert report["ok"] is True
    assert report["elapsed_ms"] == 1234
    assert [f["severity"] for f in report["findings"]] == ["high", "low", "low"]
    assert report["totals"] == {"high": 1, "medium": 0, "low": 2, "total": 3}


def test_validate_payload_accepts_code_and_default_filename():
    fields = validate_payload({"code": "print('hi')\n"})
    assert fields["filename"] == "untitled.py"
    assert fields["code"] == "print('hi')\n"
    assert fields["diff"] == ""


def test_validate_payload_rejects_empty_body():
    for body in ({"code": "   "}, {}, {"code": ""}):
        try:
            validate_payload(body)
        except ValueError as exc:
            assert "Paste some code" in str(exc)
        else:
            raise AssertionError(f"expected ValueError for {body!r}")


def test_validate_payload_rejects_oversized_code():
    try:
        validate_payload({"code": "x" * (MAX_CODE_CHARS + 1)})
    except ValueError as exc:
        assert "too large" in str(exc)
    else:
        raise AssertionError("expected ValueError for oversized code")


def test_validate_payload_rejects_non_object():
    try:
        validate_payload(["not", "an", "object"])
    except ValueError as exc:
        assert "JSON object" in str(exc)
    else:
        raise AssertionError("expected ValueError for a non-object body")


def test_validate_impact_payload_requires_a_diff():
    for body in ({}, {"diff": "   "}, {"diff": 5}):
        try:
            validate_impact_payload(body, ".")
        except ValueError as exc:
            assert "Paste a diff" in str(exc) or "must be a string" in str(exc)
        else:
            raise AssertionError(f"expected ValueError for {body!r}")


def test_validate_impact_payload_rejects_missing_root():
    missing = str(Path.cwd() / "definitely-not-a-real-root-404")
    try:
        validate_impact_payload({"diff": "x"}, missing)
    except ValueError as exc:
        assert "Project root not found" in str(exc)
    else:
        raise AssertionError("expected ValueError for a missing project root")


def test_validate_compare_payload_rejects_unknown_mode():
    try:
        validate_compare_payload({"diff": "x", "modes": "diff,bogus"}, ".")
    except ValueError as exc:
        assert "Unknown mode" in str(exc)
    else:
        raise AssertionError("expected ValueError for an unknown mode")


def test_build_impact_payload_lists_the_caller(tmp_path):
    (tmp_path / "service.py").write_text(
        "def display_name(user):\n    return user['name']\n",
        encoding="utf-8",
    )
    (tmp_path / "caller.py").write_text(
        "from service import display_name\n\n\ndef greet(user):\n    return 'Hello, ' + display_name(user)\n",
        encoding="utf-8",
    )
    diff = (
        "diff --git a/service.py b/service.py\n"
        "--- a/service.py\n"
        "+++ b/service.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def display_name(user):\n"
        "-    return user['name']\n"
        "+    return user.get('name')\n"
    )
    impact = analyze_diff(diff, root=tmp_path)
    payload = build_impact_payload(impact, diff=diff, root=str(tmp_path))

    assert payload["ok"] is True
    assert any(function["function"] == "display_name" for function in payload["changed"])
    assert any(caller["path"] == "caller.py" and caller["function"] == "greet" for caller in payload["callers"])
    assert any(caller["source"].startswith("def greet") for caller in payload["callers"])
    assert payload["smart_prompt_tokens"] > payload["diff_tokens"]
    assert payload["full_prompt_tokens"] > payload["diff_tokens"]
    assert payload["context_chars"] > 0


def test_rate_limiter_blocks_repeated_clients():
    limiter = RateLimiter(per_minute=1)
    assert limiter.allow("10.0.0.1")[0] is True
    allowed, message = limiter.allow("10.0.0.1")
    assert allowed is False
    assert "Too many" in message
    assert limiter.allow("10.0.0.2")[0] is True


def test_rate_limiter_daily_cap_only_counts_model_calls():
    limiter = RateLimiter(daily_limit=1)
    assert limiter.allow("a", billable=True)[0] is True
    assert limiter.allow("b", billable=True)[0] is False
    assert limiter.allow("b", billable=False)[0] is True


def test_history_round_trip_and_bad_lines(tmp_path):
    path = tmp_path / "history" / "reviews.jsonl"
    append_history(str(path), {"ts": "2026-01-01T00:00:00Z", "verdict": "comment", "summary": "one"})
    with path.open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
    append_history(str(path), {"ts": "2026-01-02T00:00:00Z", "verdict": "approve", "summary": "two"})

    entries = read_history(str(path))
    assert len(entries) == 2
    assert [entry["summary"] for entry in entries] == ["one", "two"]
    assert read_history(None) == []
