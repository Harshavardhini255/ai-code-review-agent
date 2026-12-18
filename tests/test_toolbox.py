import asyncio
import json
import os
from pathlib import Path
from unittest.mock import patch

from ai_code_review_agent.git_utils import DiffResult
from ai_code_review_agent.toolbox import (
    _github_pr_api_url,
    _github_pr_diff_url,
    analyze_impact,
    dispatch,
    load_diff,
    post_pr_comment,
    read_file,
    tool_schemas,
)

DIFF = (
    "diff --git a/service.py b/service.py\n"
    "--- a/service.py\n"
    "+++ b/service.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def display_name(user):\n"
    '-    return user["name"]\n'
    '+    return user.get("name")\n'
)


def _case(tmp_path: Path) -> Path:
    (tmp_path / "service.py").write_text(
        "def display_name(user):\n    return user.get('name')\n",
        encoding="utf-8",
    )
    (tmp_path / "caller.py").write_text(
        "from service import display_name\n\n\ndef greet(user):\n    return 'Hello, ' + display_name(user)\n",
        encoding="utf-8",
    )
    (tmp_path / "change.diff").write_text(DIFF, encoding="utf-8")
    return tmp_path


def test_tool_schemas_cover_the_toolbox():
    schemas = tool_schemas()
    names = [schema["function"]["name"] for schema in schemas]
    assert names == ["load_diff", "analyze_impact", "read_file", "review_diff", "compare_modes"]
    for schema in schemas:
        assert schema["type"] == "function"
        assert schema["function"]["parameters"]["type"] == "object"


def test_github_pr_url_maps_to_diff_url():
    assert _github_pr_diff_url("https://github.com/owner/repo/pull/17") == (
        "https://github.com/owner/repo/pull/17.diff"
    )
    assert _github_pr_diff_url("https://github.com/owner/repo/pull/17.diff") == (
        "https://github.com/owner/repo/pull/17.diff"
    )
    assert _github_pr_diff_url("https://example.com/owner/repo/pull/17") is None


def test_github_pr_url_maps_to_comment_api_url():
    assert _github_pr_api_url("https://github.com/owner/repo/pull/17") == (
        "https://api.github.com/repos/owner/repo/issues/17/comments"
    )
    assert _github_pr_api_url("https://example.com/owner/repo/pull/17") is None


def test_post_pr_comment_builds_authenticated_request():
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"html_url": "https://github.com/owner/repo/pull/17#issuecomment-1", "id": 1}'

    with patch("ai_code_review_agent.toolbox.urlopen", return_value=Response()) as mocked:
        result = post_pr_comment(
            "https://github.com/owner/repo/pull/17",
            "review body",
            token="dummy-token",
        )

    assert result["ok"] is True
    assert result["id"] == 1
    assert result["url"].endswith("#issuecomment-1")
    request = mocked.call_args.args[0]
    assert request.full_url == "https://api.github.com/repos/owner/repo/issues/17/comments"
    assert request.headers["Authorization"] == "Bearer dummy-token"
    assert json.loads(request.data.decode("utf-8")) == {"body": "review body"}


def test_post_pr_comment_requires_a_token():
    with patch.dict(os.environ, {}, clear=True):
        try:
            post_pr_comment("https://github.com/owner/repo/pull/17", "review body")
        except ValueError as exc:
            assert "GITHUB_TOKEN" in str(exc)
        else:
            raise AssertionError("expected ValueError for a missing token")


def test_unknown_tool_is_rejected():
    try:
        dispatch("delete_everything", {})
    except ValueError as exc:
        assert "Unknown tool" in str(exc)
    else:
        raise AssertionError("expected ValueError for an unknown tool")


def test_load_diff_then_analyze_impact(tmp_path):
    base = _case(tmp_path)
    loaded = load_diff("change.diff", root=str(base))
    assert loaded["ok"] is True
    assert loaded["empty"] is False
    assert "display_name" in loaded["diff"]

    impact = analyze_impact(loaded["diff"], root=str(base))
    assert impact["ok"] is True
    assert [function["function"] for function in impact["changed"]] == ["display_name"]
    assert [(caller["path"], caller["function"]) for caller in impact["callers"]] == [("caller.py", "greet")]
    assert impact["callers"][0]["source"] == ""

    with_sources = analyze_impact(loaded["diff"], root=str(base), include_sources=True)
    assert "def greet" in with_sources["callers"][0]["source"]

    via_dispatch = dispatch("analyze_impact", {"diff": loaded["diff"], "root": str(base)})
    assert via_dispatch["smart_prompt_tokens"] >= 1


def test_load_diff_reads_git_or_reports_empty(tmp_path):
    # A directory with no git repo is an error, not a crash.
    try:
        load_diff("", root=str(tmp_path))
    except ValueError as exc:
        assert "git" in str(exc).lower() or "repository" in str(exc).lower()
    else:
        raise AssertionError("expected ValueError outside a git repository")


def test_read_file_returns_a_line_range(tmp_path):
    base = _case(tmp_path)
    result = read_file("caller.py", root=str(base), start=4, end=5)
    assert result["ok"] is True
    assert result["path"] == "caller.py"
    assert result["start"] == 4 and result["end"] == 5
    assert "def greet" in result["content"]
    assert "5  " in result["content"]


def test_read_file_cannot_escape_the_project(tmp_path):
    base = _case(tmp_path)
    try:
        read_file("../outside.py", root=str(base))
    except ValueError as exc:
        assert "escapes" in str(exc)
    else:
        raise AssertionError("expected ValueError for a path outside the root")


def test_mcp_server_lists_and_calls_tools(tmp_path):
    try:
        import mcp  # noqa: F401
    except ImportError:
        return  # optional extra; the core tests still run without it

    from ai_code_review_agent.mcp_server import build_server

    base = _case(tmp_path)
    server = build_server()
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert {"load_diff", "analyze_impact", "read_file", "review_diff", "compare_modes"} <= names

    result = asyncio.run(
        server.call_tool("analyze_impact", {"diff": DIFF, "root": str(base)})
    )
    assert result.is_error in (None, False)
    payload = json.loads(result.content[0].text)
    assert payload["changed"][0]["function"] == "display_name"
    assert payload["callers"][0]["function"] == "greet"


def test_load_diff_on_clean_tree_suggests_a_base(tmp_path):
    base = _case(tmp_path)
    state = {"branch": "main", "commit": "abc1234", "subject": "Last commit"}
    with patch(
        "ai_code_review_agent.toolbox.get_working_diff",
        return_value=DiffResult(diff="", source="working"),
    ), patch("ai_code_review_agent.toolbox.get_head_state", return_value=state):
        result = load_diff(root=str(base))

    assert result["empty"] is True
    assert "HEAD~1" in result["hint"]
    assert "origin/main" in result["hint"]
    assert result["head"] == state


def test_load_diff_caps_a_large_diff(tmp_path):
    base = _case(tmp_path)
    big = "diff --git a/big.py b/big.py\n--- a/big.py\n+++ b/big.py\n@@ -1 +1 @@\n"
    big += "+" + ("x" * 40 + "\n") * 800
    (base / "big.diff").write_text(big, encoding="utf-8")

    result = load_diff("big.diff", root=str(base))

    assert result["too_large"] is True
    assert result["tokens"] > 6_000
    assert "diff" not in result
    assert result["preview"]
    assert "review_diff" in result["message"]


def test_analyze_impact_can_load_a_diff_file(tmp_path):
    base = _case(tmp_path)
    result = analyze_impact(root=str(base), diff_file="change.diff")
    assert result["ok"] is True
    assert [item["function"] for item in result["changed"]] == ["display_name"]
    assert result["source"].endswith("change.diff")


def test_analyze_impact_can_load_a_git_base(tmp_path):
    base = _case(tmp_path)
    with patch(
        "ai_code_review_agent.toolbox.get_diff",
        return_value=DiffResult(diff=DIFF, source="HEAD~1...HEAD"),
    ):
        result = analyze_impact(base="HEAD~1", root=str(base))

    assert result["ok"] is True
    assert result["source"] == "HEAD~1...HEAD"
    assert [item["function"] for item in result["changed"]] == ["display_name"]
