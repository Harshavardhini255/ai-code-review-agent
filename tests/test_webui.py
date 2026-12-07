from ai_code_review_agent import __version__
from ai_code_review_agent.reviewer import ReviewResult
from ai_code_review_agent.webui import (
    MAX_CODE_CHARS,
    build_report,
    render_page,
    request_is_local,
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
