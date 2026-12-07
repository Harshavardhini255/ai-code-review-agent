import difflib
import os
from unittest.mock import patch

from ai_code_review_agent.budget import (
    content_token_budget,
    estimate_prompt_tokens,
    plan_diff_chunks,
    prompt_budget,
    split_diff_by_file,
    trim_to_tokens,
)
from ai_code_review_agent.modes import review_mode
from ai_code_review_agent.reviewer import Finding, ReviewError, ReviewResult


def _diff(files=3, lines=20):
    blocks = []
    for index in range(files):
        body = "\n".join(
            f"+    value_{line} = compute_value_{line}(input_{line})  # padding"
            for line in range(lines)
        )
        blocks.append(
            f"diff --git a/module_{index}.py b/module_{index}.py\n"
            f"--- a/module_{index}.py\n"
            f"+++ b/module_{index}.py\n"
            f"@@ -1,1 +1,{lines} @@\n"
            f"{body}\n"
        )
    return "".join(blocks)


def test_prompt_budget_prefers_explicit_then_env():
    assert prompt_budget(9000) == 9000
    with patch.dict(os.environ, {"AICR_MAX_PROMPT_TOKENS": "12000"}, clear=False):
        assert prompt_budget() == 12000
    with patch.dict(
        os.environ,
        {"AICR_MAX_PROMPT_TOKENS": "8000", "AICR_BASE_URL": "https://api.groq.com/openai/v1"},
        clear=False,
    ):
        assert prompt_budget() == 8000


def test_prompt_budget_rejects_invalid_env():
    with patch.dict(os.environ, {"AICR_MAX_PROMPT_TOKENS": "lots"}, clear=False):
        try:
            prompt_budget()
        except ValueError as exc:
            assert "integer" in str(exc)
        else:
            raise AssertionError("expected ValueError for a non-integer budget")


def test_groq_gets_a_conservative_default():
    with patch.dict(os.environ, {"AICR_BASE_URL": "https://api.groq.com/openai/v1"}, clear=True):
        assert prompt_budget() == 7000


def test_split_diff_keeps_file_blocks_intact():
    blocks = split_diff_by_file(_diff(files=3, lines=2))
    assert len(blocks) == 3
    assert all(block.startswith("diff --git ") for block in blocks)


def test_plan_chunks_bounds_each_chunk():
    diff = _diff(files=3, lines=5)
    plan = plan_diff_chunks(diff, max_tokens=150)
    assert len(plan.chunks) >= 2
    for chunk in plan.chunks:
        assert chunk.startswith("diff --git ")
    # Nothing is silently dropped when the chunks fit under the cap.
    assert plan.truncated is False


def test_plan_marks_a_trimmed_hunk():
    plan = plan_diff_chunks(_diff(files=1, lines=200), max_tokens=100)
    assert plan.truncated is True
    assert len(plan.chunks) == 1


def test_trim_to_tokens_marks_the_omission():
    text = "x" * 10_000
    trimmed, changed = trim_to_tokens(text, max_tokens=100, marker="context")
    assert changed is True
    assert len(trimmed) < len(text)
    assert "omitted" in trimmed


def test_review_mode_splits_and_merges_findings():
    diff = _diff(files=3, lines=20)
    calls = []

    def fake_review(**kwargs):
        calls.append(kwargs)
        return ReviewResult(
            summary="chunk summary",
            findings=[
                Finding(
                    severity="high",
                    category="bug",
                    location=f"module_{len(calls)}.py:1",
                    issue=f"unique issue {len(calls)}",
                    evidence="evidence",
                    suggestion="fix",
                )
            ],
            verdict="request_changes",
            usage={
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "total_tokens": 12,
                "estimated": False,
            },
        )

    with patch("ai_code_review_agent.modes.review_code", side_effect=fake_review):
        result = review_mode(
            mode="diff",
            diff=diff,
            filename="large.diff",
            prompt_tokens=1800,
            api_key="test-key",
            base_url="http://localhost:1/v1",
            model="test-model",
        )

    assert len(calls) >= 2
    assert result.chunks == len(calls)
    assert result.usage["chunks"] == len(calls)
    assert result.usage["prompt_budget"] == 1800
    assert result.usage["total_tokens"] == 12 * len(calls)
    assert len(result.findings) == len(calls)
    assert "chunks" in result.summary
    assert result.raw["chunks"] == result.chunks
    assert len(result.raw["findings"]) == len(result.findings)


def test_review_mode_drops_duplicate_findings():
    diff = _diff(files=3, lines=20)

    def fake_review(**kwargs):
        return ReviewResult(
            summary="same",
            findings=[
                Finding(
                    severity="high",
                    category="bug",
                    location="app.py:5",
                    issue="same issue",
                    evidence="evidence",
                    suggestion="fix",
                )
            ],
            verdict="request_changes",
            usage={"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
        )

    with patch("ai_code_review_agent.modes.review_code", side_effect=fake_review):
        result = review_mode(
            mode="diff",
            diff=diff,
            filename="large.diff",
            prompt_tokens=1800,
            api_key="test-key",
            base_url="http://localhost:1/v1",
            model="test-model",
        )

    assert result.chunks >= 2
    assert len(result.findings) == 1


def test_plan_chunks_caps_the_number_of_calls():
    plan = plan_diff_chunks(_diff(files=10, lines=5), max_tokens=80, max_chunks=2)
    assert len(plan.chunks) == 2
    assert plan.truncated is True
    assert "omitted" in plan.chunks[-1]


def test_smart_chunking_builds_context_per_chunk(tmp_path):
    blocks = []
    for index in range(8):
        old = f"def compute_{index}(value):\n" + "".join(
            f"    step_{line} = {line}\n" for line in range(10)
        ) + "    return value\n"
        new = old.replace("    return value\n", "    return value + 1\n")
        (tmp_path / f"module_{index}.py").write_text(new, encoding="utf-8")
        body = "".join(
            difflib.unified_diff(
                old.splitlines(True),
                new.splitlines(True),
                fromfile=f"a/module_{index}.py",
                tofile=f"b/module_{index}.py",
            )
        )
        blocks.append(f"diff --git a/module_{index}.py b/module_{index}.py\n{body}")
    diff = "".join(blocks)
    calls = []

    def fake_review(**kwargs):
        calls.append(kwargs)
        return ReviewResult(
            summary="ok",
            verdict="comment",
            usage={"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
        )

    with patch("ai_code_review_agent.modes.review_code", side_effect=fake_review):
        result = review_mode(
            mode="smart",
            diff=diff,
            root=str(tmp_path),
            filename="changes.diff",
            prompt_tokens=1200,
            api_key="test-key",
            base_url="http://localhost:1/v1",
            model="test-model",
        )

    assert result.chunks >= 2
    assert len(calls) == result.chunks
    assert all("diff --git" in call["diff"] for call in calls)
    assert any(call["context"] for call in calls)


def test_review_mode_keeps_partial_results_when_a_chunk_fails():
    diff = _diff(files=3, lines=20)
    calls = []

    def fake_review(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise ReviewError("simulated provider failure")
        return ReviewResult(
            summary="ok",
            findings=[
                Finding("high", "bug", "app.py:3", "real issue", "evidence", "fix")
            ],
            verdict="request_changes",
            usage={"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
        )

    with patch("ai_code_review_agent.modes.review_code", side_effect=fake_review):
        result = review_mode(
            mode="diff",
            diff=diff,
            filename="large.diff",
            prompt_tokens=1800,
            api_key="test-key",
            base_url="http://localhost:1/v1",
            model="test-model",
        )

    assert result.chunks >= 2
    assert len(result.findings) == 1
    assert result.usage["failed_chunks"] == 1
    assert result.raw["errors"]
    assert "could not be reviewed" in result.summary


def test_review_mode_raises_when_every_chunk_fails():
    diff = _diff(files=3, lines=20)
    with patch(
        "ai_code_review_agent.modes.review_code",
        side_effect=ReviewError("provider down"),
    ):
        try:
            review_mode(
                mode="diff",
                diff=diff,
                filename="large.diff",
                prompt_tokens=1800,
                api_key="test-key",
                base_url="http://localhost:1/v1",
                model="test-model",
            )
        except ReviewError as exc:
            assert "provider down" in str(exc)
        else:
            raise AssertionError("expected every-chunk failure to raise")


def test_estimate_prompt_tokens_grows_with_context():
    base = estimate_prompt_tokens(filename="x.py", diff="a" * 100)
    larger = estimate_prompt_tokens(filename="x.py", diff="a" * 100, context="b" * 400)
    assert larger > base
    assert content_token_budget(7000, "x.py") > 0
