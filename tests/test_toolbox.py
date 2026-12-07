import asyncio
import json
from pathlib import Path

from ai_code_review_agent.toolbox import (
    analyze_impact,
    dispatch,
    load_diff,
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
    assert "def greet" in impact["callers"][0]["source"]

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
