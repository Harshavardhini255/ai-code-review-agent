"""Provider-native tool-calling agent loop.

This is the agentic path that works with any OpenAI-compatible chat
completions endpoint: the model receives the toolbox schemas, chooses tools,
and the loop feeds the JSON results back until it produces an answer. No
extra SDK is required.

Google ADK provides the same loop through its own runner in
:mod:`ai_code_review_agent.agent`; this module exists so the agent still runs
on hosts where ADK's optional model adapters are unavailable.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .reviewer import _get_config, call_llm_message
from .toolbox import dispatch, tool_schemas

AGENT_SYSTEM_PROMPT = """\
You are an agentic Python code reviewer. You have tools; use them instead of guessing.

- Call load_diff when the user names a .diff/.patch file or asks about "the current changes".
- If load_diff reports too_large, do not paste it; call analyze_impact or review_diff
  with base='<ref>' or diff_file='<path>' so the server loads and chunks it.
- Call analyze_impact to see the changed functions and the project functions that call them.
- Call read_file to inspect a caller the analysis points at, using its line numbers.
- Call review_diff with mode="smart" to review the patch and the impacted callers.
- Call compare_modes when the user asks about context cost or diff-only vs full vs smart.
- Cite the exact file and line numbers returned by the tools. A bug in a caller file is
  a real finding even though that file is not in the diff.
- Do not invent paths or line numbers, and do not execute the code under review.
"""

MAX_STEPS = 6


def _parse_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def run_tool_agent(
    prompt: str,
    *,
    root: str = ".",
    base: str = "",
    max_steps: int = MAX_STEPS,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    """Run the tool-calling loop and return the answer plus every tool step."""
    if not prompt.strip():
        raise ValueError("Give the agent a prompt to work on.")
    project = Path(root or ".").expanduser().resolve()
    if not project.is_dir():
        raise ValueError(f"Project root not found: {root}")

    key, url, chosen_model = _get_config(api_key, base_url, model)
    system = AGENT_SYSTEM_PROMPT + f"\nProject root: {project}"
    if base:
        system += (
            f"\nReview base ref: {base}. Pass base='{base}' to analyze_impact, "
            "review_diff or compare_modes so the server loads and chunks the diff. "
            "Do not copy a large patch through the conversation."
        )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": prompt},
    ]
    tools = tool_schemas()
    steps: list[dict[str, Any]] = []
    totals = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "estimated": False}

    for _ in range(max(1, max_steps)):
        message, usage = call_llm_message(
            messages=messages,
            tools=tools,
            api_key=key,
            base_url=url,
            model=chosen_model,
            timeout=timeout,
        )
        for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
            totals[field] += int(usage.get(field) or 0)
        totals["estimated"] = bool(totals["estimated"] or usage.get("estimated"))

        tool_calls = message.get("tool_calls") or []
        assistant: dict[str, Any] = {
            "role": "assistant",
            "content": message.get("content") or "",
        }
        if tool_calls:
            assistant["tool_calls"] = tool_calls
        messages.append(assistant)

        if not tool_calls:
            return {
                "ok": True,
                "answer": message.get("content") or "",
                "steps": steps,
                "usage": totals,
                "model": chosen_model,
                "stopped": "final",
            }

        for call in tool_calls:
            function = call.get("function") or {}
            name = str(function.get("name") or "")
            arguments = _parse_arguments(function.get("arguments"))
            arguments.setdefault("root", str(project))
            if base and name in {"load_diff", "analyze_impact", "review_diff", "compare_modes"}:
                arguments.setdefault("base", base)
            try:
                result = dispatch(name, arguments)
                ok = bool(result.get("ok", True))
                error = ""
            except Exception as exc:  # return the error to the model, not the caller
                result = {"ok": False, "error": str(exc)}
                ok = False
                error = str(exc)
            steps.append(
                {
                    "tool": name,
                    "arguments": arguments,
                    "ok": ok,
                    "error": error,
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id") or f"call_{len(steps)}",
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )

    return {
        "ok": True,
        "answer": f"Stopped after {max_steps} steps without a final answer.",
        "steps": steps,
        "usage": totals,
        "model": chosen_model,
        "stopped": "max_steps",
    }
