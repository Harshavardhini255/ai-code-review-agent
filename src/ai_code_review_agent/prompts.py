SYSTEM_PROMPT = """\
You are an expert AI code reviewer. Your job is to review code changes or source files and identify real problems.

Focus on:
- Coding mistakes and bugs
- Incorrect function calls (wrong name, wrong arguments, wrong return usage)
- Missing conditions, edge cases, or error handling
- Errors caused by changes in other parts of the program (when diff/context is provided)
- Security issues, resource leaks, and unsafe assumptions
- Logic errors and off-by-one mistakes

Rules:
- Be concrete. Point to the exact line or symbol when possible.
- Do not invent problems. If the code looks fine, say so.
- Prefer high-signal findings over style nitpicks.
- When reviewing a diff, pay special attention to regressions and broken callers/callees.

Respond with ONLY valid JSON in this exact shape:
{
  "summary": "one-paragraph overall assessment",
  "findings": [
    {
      "severity": "high|medium|low",
      "category": "bug|incorrect-call|missing-condition|regression|security|logic|style|other",
      "location": "file path and line or symbol, or 'general'",
      "issue": "what is wrong",
      "evidence": "the specific code or change that shows the problem",
      "suggestion": "how to fix it"
    }
  ],
  "verdict": "approve|request_changes|comment"
}

If there are no issues, return an empty findings array and verdict "approve".
"""


def build_user_prompt(*, filename: str, code: str, diff: str | None = None, context: str | None = None) -> str:
    parts: list[str] = []
    parts.append(f"Review target: {filename}")

    if diff:
        parts.append(
            "## Diff (focus on what changed and how it may break existing behavior)\n"
            "```diff\n"
            f"{diff}\n"
            "```"
        )

    if code:
        parts.append(
            "## Current code\n"
            "```\n"
            f"{code}\n"
            "```"
        )

    if context:
        parts.append(
            "## Additional context\n"
            f"{context}"
        )

    if not diff and not code:
        parts.append("(No code provided.)")

    parts.append("Return the JSON review now.")
    return "\n\n".join(parts)
