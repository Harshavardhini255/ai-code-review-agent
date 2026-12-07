import json
from pathlib import Path
from unittest.mock import patch

from ai_code_review_agent import tool_agent

DIFF = (
    "diff --git a/service.py b/service.py\n"
    "--- a/service.py\n"
    "+++ b/service.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def display_name(user):\n"
    '-    return user["name"]\n'
    '+    return user.get("name")\n'
)

USAGE = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12, "estimated": False}


def test_agent_calls_a_tool_then_answers(tmp_path):
    (tmp_path / "service.py").write_text(
        "def display_name(user):\n    return user.get('name')\n",
        encoding="utf-8",
    )
    (tmp_path / "caller.py").write_text(
        "from service import display_name\n\n\ndef greet(user):\n    return 'Hello, ' + display_name(user)\n",
        encoding="utf-8",
    )

    tool_call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "analyze_impact",
                    "arguments": json.dumps({"diff": DIFF, "root": str(tmp_path)}),
                },
            }
        ],
    }
    final = {"role": "assistant", "content": "greet will raise TypeError on None."}
    replies = iter([(tool_call, USAGE), (final, USAGE)])
    seen = []

    def fake_call(**kwargs):
        # The loop keeps mutating its message list, so keep a snapshot.
        seen.append({**kwargs, "messages": list(kwargs["messages"])})
        return next(replies)

    with patch.object(tool_agent, "call_llm_message", side_effect=fake_call):
        result = tool_agent.run_tool_agent(
            "Analyze the diff.",
            root=str(tmp_path),
            api_key="test-key",
            base_url="http://localhost:1/v1",
            model="test-model",
            max_steps=3,
        )

    assert result["stopped"] == "final"
    assert result["answer"] == "greet will raise TypeError on None."
    assert result["steps"] == [
        {
            "tool": "analyze_impact",
            "arguments": {"diff": DIFF, "root": str(tmp_path)},
            "ok": True,
            "error": "",
        }
    ]
    assert result["usage"]["total_tokens"] == 24
    assert seen[1]["messages"][-1]["role"] == "tool"
    assert seen[1]["messages"][-1]["tool_call_id"] == "call_1"
    payload = json.loads(seen[1]["messages"][-1]["content"])
    assert payload["callers"][0]["function"] == "greet"


def test_agent_stops_at_max_steps(tmp_path):
    looping = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_x",
                "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": "missing.py"})},
            }
        ],
    }

    with patch.object(tool_agent, "call_llm_message", return_value=(looping, USAGE)):
        result = tool_agent.run_tool_agent(
            "Loop.",
            root=str(tmp_path),
            api_key="test-key",
            base_url="http://localhost:1/v1",
            model="test-model",
            max_steps=2,
        )

    assert result["stopped"] == "max_steps"
    assert len(result["steps"]) == 2
    assert all(step["ok"] is False for step in result["steps"])
    assert "not found" in result["steps"][0]["error"].lower()


def test_agent_prompt_includes_base_ref(tmp_path):
    final = ({"role": "assistant", "content": "ok"}, USAGE)
    with patch.object(tool_agent, "call_llm_message", return_value=final) as fake:
        result = tool_agent.run_tool_agent(
            "Review the last commit.",
            root=str(tmp_path),
            base="HEAD~1",
            api_key="test-key",
            base_url="http://localhost:1/v1",
            model="test-model",
            max_steps=1,
        )

    system = fake.call_args.kwargs["messages"][0]["content"]
    assert "HEAD~1" in system
    assert "base='HEAD~1'" in system
    assert result["answer"] == "ok"


def test_agent_injects_base_into_tool_calls(tmp_path):
    (tmp_path / "service.py").write_text(
        "def display_name(user):\n    return user.get('name')\n",
        encoding="utf-8",
    )
    tool_call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_base",
                "type": "function",
                "function": {
                    "name": "analyze_impact",
                    "arguments": json.dumps({"diff": DIFF, "root": str(tmp_path)}),
                },
            }
        ],
    }
    final = {"role": "assistant", "content": "done"}
    replies = iter([(tool_call, USAGE), (final, USAGE)])

    with patch.object(tool_agent, "call_llm_message", side_effect=lambda **kwargs: next(replies)):
        result = tool_agent.run_tool_agent(
            "Analyze.",
            root=str(tmp_path),
            base="HEAD~1",
            api_key="test-key",
            base_url="http://localhost:1/v1",
            model="test-model",
            max_steps=2,
        )

    assert result["steps"][0]["arguments"]["base"] == "HEAD~1"
    assert result["steps"][0]["ok"] is True
