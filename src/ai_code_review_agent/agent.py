"""Google ADK agent wired to the aicr review toolbox.

The agent gives an ADK model five ``FunctionTool``s, so the model decides
when to inspect a diff's blast radius, when to review it, and when to run the
three-mode comparison. That is the agentic loop: tool calling plus a model
that chooses the next step.

Run it with the ADK CLI:

    adk run src/ai_code_review_agent/agent.py
    adk web src/ai_code_review_agent

or from this package:

    aicr adk "Review the current diff in examples/impact_case"
"""

from __future__ import annotations

import os

from .reviewer import _load_dotenv
from .toolbox import analyze_impact, compare_modes, load_diff, read_file, review_diff

AGENT_INSTRUCTION = """\
You are an expert AI code reviewer working inside a Python project.

You have five tools:
- load_diff: load a .diff/.patch file or the project's git changes.
- analyze_impact: find the functions a diff changes and every project function that calls them.
- read_file: inspect a caller or callee by path and line range.
- review_diff: review a diff with a chosen context strategy (diff, full, or smart).
- compare_modes: review one diff with all three strategies and compare findings, tokens and time.

Work in this order:
1. Call load_diff when the user names a file or asks about "the current changes".
   If it reports `too_large`, do not paste the patch: call analyze_impact or
   review_diff with base="<ref>" or diff_file="<path>" instead.
2. Call analyze_impact to see the blast radius of the patch.
3. Call review_diff with mode="smart" to review the patch plus the impacted callers.
4. If the user asks whether a diff-only review would miss something, call compare_modes.

Report findings with the exact file and line number a tool returned. A bug in
a caller file is a real finding even though that file is not in the diff.
Never invent a path or line number. Do not run or import the code under review.
"""


def _model_config(explicit: str | None = None) -> tuple[str, dict[str, object]]:
    """Pick an ADK/LiteLLM model from AICR_ADK_MODEL or the existing AICR config."""
    _load_dotenv()
    model = explicit or os.environ.get("AICR_ADK_MODEL")
    if model:
        return model, {}

    base = (os.environ.get("AICR_BASE_URL") or "").lower()
    name = os.environ.get("AICR_MODEL") or "gpt-4o-mini"
    key = os.environ.get("AICR_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""

    if "groq" in base:
        if key:
            os.environ.setdefault("GROQ_API_KEY", key)
        return f"groq/{name}", {}
    if "openai" in base and "azure" not in base:
        if key:
            os.environ.setdefault("OPENAI_API_KEY", key)
        return f"openai/{name}", {}
    if base:
        # Any other OpenAI-compatible endpoint (Ollama, vLLM, a proxy).
        return f"openai/{name}", {"api_base": base, "api_key": key or "local"}
    return name, {}


def build_agent(*, model: str | None = None):
    """Build the ADK LlmAgent with the review toolbox as FunctionTools."""
    try:
        from google.adk.agents import LlmAgent
        from google.adk.tools import FunctionTool
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise RuntimeError(
            "The ADK agent needs the 'adk' extra. Install it with: pip install -e .[adk]"
        ) from exc

    chosen, options = _model_config(model)
    if "/" in chosen:  # provider/model -> ADK's LiteLLM adapter
        try:
            from google.adk.models.lite_llm import LiteLlm
        except ImportError as exc:  # pragma: no cover - depends on optional extra
            raise RuntimeError(
                "ADK's LiteLLM adapter is missing. Install it with: pip install -e .[adk], "
                "or use a Gemini model id (which needs only google-adk)."
            ) from exc
        llm = LiteLlm(model=chosen, **options)
    else:
        llm = chosen

    return LlmAgent(
        name="aicr_reviewer",
        model=llm,
        description="Reviews Python diffs and finds broken callers using AST and a call graph.",
        instruction=AGENT_INSTRUCTION,
        tools=[
            FunctionTool(load_diff),
            FunctionTool(analyze_impact),
            FunctionTool(read_file),
            FunctionTool(review_diff),
            FunctionTool(compare_modes),
        ],
    )


async def _run_once_async(prompt: str, model: str | None) -> str:
    from google.adk.runners import InMemoryRunner

    chosen, _ = _model_config(model)
    if "/" in chosen:
        # LiteLLM is ADK's adapter for non-Gemini providers. Import it up
        # front so a broken install gives one clear error, not a traceback
        # from inside the runner.
        try:
            import litellm  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "The ADK model adapter could not load (LiteLLM import failed: "
                f"{exc}). Use `aicr agent` for the provider-native tool loop, or "
                "configure a Gemini model with GOOGLE_API_KEY."
            ) from exc

    agent = build_agent(model=model)
    runner = InMemoryRunner(agent=agent, app_name="aicr")
    events = await runner.run_debug(prompt, quiet=True)

    parts: list[str] = []
    for event in events:
        if event.is_final_response() and event.content and event.content.parts:
            parts.extend(part.text or "" for part in event.content.parts)
    return "\n".join(part for part in parts if part).strip() or "(The agent returned no text.)"


def run_once(prompt: str, *, model: str | None = None) -> str:
    """Run one prompt through the ADK agent and return its final text."""
    try:
        from google.adk.runners import InMemoryRunner  # noqa: F401
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise RuntimeError(
            "The ADK agent needs the 'adk' extra. Install it with: pip install -e .[adk]"
        ) from exc

    import asyncio

    return asyncio.run(_run_once_async(prompt, model))


# The ADK CLI discovers this attribute (`adk run .../agent.py`).
try:
    root_agent = build_agent()
except RuntimeError:  # optional extra not installed
    root_agent = None
