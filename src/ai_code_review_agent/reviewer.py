from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from .impact import estimate_tokens
from .prompts import SYSTEM_PROMPT, build_user_prompt

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_RETRIES = 3


def _reasoning_effort(base_url: str, model: str) -> str | None:
    """Reasoning budget for models that expose one.

    Groq's gpt-oss models reason by default and can spend the whole completion
    budget before writing an answer, which shows up as an empty JSON response.
    Low effort leaves room for the review. Other providers get no extra field.
    """
    raw = os.environ.get("AICR_REASONING_EFFORT", "").strip()
    if raw:
        return raw
    hint = f"{base_url} {model}".lower()
    if "groq" in hint or "gpt-oss" in hint:
        return "low"
    return None


class ReviewError(RuntimeError):
    """Raised when the review cannot be completed."""


@dataclass
class Finding:
    severity: str
    category: str
    location: str
    issue: str
    evidence: str
    suggestion: str
    corrected_code: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Finding":
        return cls(
            severity=str(data.get("severity", "medium")).lower(),
            category=str(data.get("category", "other")),
            location=str(data.get("location", "general")),
            issue=str(data.get("issue", "")).strip(),
            evidence=str(data.get("evidence", "")).strip(),
            suggestion=str(data.get("suggestion", "")).strip(),
            corrected_code=str(data.get("corrected_code", "")).strip(),
        )


_SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
_ISSUE_FILLER = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "causes", "cause",
    "code", "could", "does", "for", "from", "has", "have", "if", "in", "is",
    "it", "its", "may", "missing", "not", "of", "on", "or", "should", "that",
    "the", "then", "this", "to", "when", "which", "will", "with",
}


def _normalize_issue(value: str) -> str:
    text = value.lower().replace("`", " ")
    text = re.sub(r"[^a-z0-9_]+", " ", text)
    return " ".join(token for token in text.split() if token not in _ISSUE_FILLER)


def _location_file(value: str) -> str:
    text = value.strip().lower().replace("\\", "/")
    return re.sub(r":\d+(?:-\d+)?$", "", text).strip()


def _issue_tokens(value: str) -> set[str]:
    return set(_normalize_issue(value).split())


def _same_root_cause(first: Finding, second: Finding) -> bool:
    first_issue = _normalize_issue(first.issue)
    second_issue = _normalize_issue(second.issue)
    first_location = first.location.strip().lower()
    second_location = second.location.strip().lower()

    if first_location == second_location and first_issue == second_issue:
        return True
    if not first_issue or not second_issue:
        return False

    if first_location == second_location:
        if SequenceMatcher(None, first_issue, second_issue).ratio() >= 0.8:
            return True

    first_file = _location_file(first.location)
    second_file = _location_file(second.location)
    same_category = first.category.strip().lower() == second.category.strip().lower()
    if not first_file or first_file != second_file or not same_category:
        return False

    if first_issue == second_issue:
        return True
    if SequenceMatcher(None, first_issue, second_issue).ratio() >= 0.86:
        return True
    first_tokens = _issue_tokens(first.issue)
    second_tokens = _issue_tokens(second.issue)
    if first_tokens and second_tokens:
        overlap = len(first_tokens & second_tokens) / len(first_tokens | second_tokens)
        return overlap >= 0.8
    return False


def dedupe_findings(findings: list[Finding]) -> list[Finding]:
    """Drop repeated reports of the same root cause, keeping the highest severity."""
    kept: list[Finding] = []
    for finding in findings:
        duplicate_at = next(
            (index for index, existing in enumerate(kept) if _same_root_cause(existing, finding)),
            None,
        )
        if duplicate_at is None:
            kept.append(finding)
            continue
        existing = kept[duplicate_at]
        if _SEVERITY_RANK.get(finding.severity, 9) < _SEVERITY_RANK.get(existing.severity, 9):
            kept[duplicate_at] = finding
    return kept


@dataclass
class ReviewResult:
    summary: str
    findings: list[Finding] = field(default_factory=list)
    verdict: str = "comment"
    raw: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] | None = None
    chunks: int = 1
    truncated: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReviewResult":
        findings = dedupe_findings(
            [Finding.from_dict(f) for f in data.get("findings", []) if isinstance(f, dict)]
        )
        raw = dict(data)
        raw["findings"] = [
            {
                "severity": finding.severity,
                "category": finding.category,
                "location": finding.location,
                "issue": finding.issue,
                "evidence": finding.evidence,
                "suggestion": finding.suggestion,
                "corrected_code": finding.corrected_code,
            }
            for finding in findings
        ]
        return cls(
            summary=str(data.get("summary", "")).strip(),
            findings=findings,
            verdict=str(data.get("verdict", "comment")).strip().lower(),
            raw=raw,
        )


@dataclass
class LLMResponse:
    content: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    estimated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "estimated": self.estimated,
        }


def _load_dotenv() -> None:
    """Load a local .env file if present (simple KEY=VALUE parser)."""
    env_path = os.path.join(os.getcwd(), ".env")
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        # .env is optional; ignore read issues.
        return


def _get_config(api_key: str | None, base_url: str | None, model: str | None) -> tuple[str, str, str]:
    _load_dotenv()
    key = api_key or os.environ.get("AICR_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if not key:
        raise ReviewError(
            "No API key found. Set AICR_API_KEY (or OPENAI_API_KEY) in your environment or in a .env file. "
            "See .env.example."
        )
    url = (base_url or os.environ.get("AICR_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    mdl = model or os.environ.get("AICR_MODEL") or DEFAULT_MODEL
    return key, url, mdl


def _extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    # Strip markdown fences if the model wrapped the JSON.
    if text.startswith("```"):
        lines = text.splitlines()
        # drop first fence line and possible trailing fence
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    # Try direct parse first.
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # Fallback: find the first JSON object in the text.
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError as exc:
            raise ReviewError(f"Model returned invalid JSON: {exc}") from exc
    raise ReviewError("Model response did not contain a JSON object.")


def suggested_delay(detail: str, attempt: int, retry_after: str | None = None) -> float:
    """Pick how long to wait before retrying a rate-limited request."""
    if retry_after:
        try:
            return max(0.0, min(float(retry_after), 30.0))
        except ValueError:
            pass
    match = re.search(r"try again in ([\d.]+)\s*s", detail, re.IGNORECASE)
    if match:
        try:
            return min(float(match.group(1)) + 0.25, 30.0)
        except ValueError:
            pass
    return float(min(2**attempt, 16))


def _post_chat(payload: dict[str, Any], *, api_key: str, base_url: str, timeout: int) -> dict[str, Any]:
    """POST a chat completions payload and return the parsed response."""
    endpoint = f"{base_url}/chat/completions"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            # Some providers sit behind Cloudflare, which rejects urllib's
            # default User-Agent with "error code: 1010".
            "User-Agent": "aicr/0.1",
        },
        method="POST",
    )

    body = ""
    for attempt in range(MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8")
            break
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            if exc.code in RETRYABLE_STATUS and attempt < MAX_RETRIES:
                time.sleep(suggested_delay(detail, attempt, exc.headers.get("Retry-After") if exc.headers else None))
                continue
            raise ReviewError(f"API request failed ({exc.code}): {detail[:500]}") from exc
        except urllib.error.URLError as exc:
            raise ReviewError(f"Could not reach the API at {endpoint}: {exc.reason}") from exc
        except TimeoutError as exc:
            raise ReviewError(
                f"The API request timed out after {timeout}s. "
                "If you're using a local model, make sure it's running and loaded (e.g., run `ollama run <model> \"ok\"` once), "
                "or retry with a larger --timeout."
            ) from exc

    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ReviewError(f"API returned non-JSON response: {body[:300]}") from exc
    if not isinstance(parsed, dict):
        raise ReviewError(f"Unexpected API response shape: {json.dumps(parsed)[:500]}")
    return parsed


def call_llm_response(
    *,
    system: str,
    user: str,
    api_key: str,
    base_url: str,
    model: str,
    timeout: int = 60,
) -> LLMResponse:
    """Call the chat completions endpoint and keep the token usage report."""
    payload = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "response_format": {"type": "json_object"},
    }
    effort = _reasoning_effort(base_url, model)
    if effort:
        payload["reasoning_effort"] = effort
    parsed = _post_chat(payload, api_key=api_key, base_url=base_url, timeout=timeout)

    try:
        content = parsed["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ReviewError(f"Unexpected API response shape: {json.dumps(parsed)[:500]}") from exc

    usage = parsed.get("usage") if isinstance(parsed, dict) else None
    if isinstance(usage, dict) and usage.get("prompt_tokens") is not None:
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
        estimated = False
    else:
        # Some proxies strip the usage block; fall back to a character estimate.
        prompt_tokens = estimate_tokens(system) + estimate_tokens(user)
        completion_tokens = estimate_tokens(content)
        total_tokens = prompt_tokens + completion_tokens
        estimated = True

    return LLMResponse(
        content=content,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        estimated=estimated,
    )


def call_llm_message(
    *,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    api_key: str,
    base_url: str,
    model: str,
    timeout: int = 60,
    temperature: float = 0.1,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call chat completions with an explicit message list, optionally with tools.

    Returns the assistant message (which may contain ``tool_calls``) and a
    normalized usage report. Adapters that keep their own conversation state,
    such as the tool-calling agent loop, use this instead of
    :func:`call_llm_response`.
    """
    payload: dict[str, Any] = {
        "model": model,
        "temperature": temperature,
        "messages": messages,
    }
    effort = _reasoning_effort(base_url, model)
    if effort:
        payload["reasoning_effort"] = effort
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    parsed = _post_chat(payload, api_key=api_key, base_url=base_url, timeout=timeout)

    try:
        message = parsed["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ReviewError(f"Unexpected API response shape: {json.dumps(parsed)[:500]}") from exc
    if not isinstance(message, dict):
        raise ReviewError(f"Unexpected assistant message: {json.dumps(message)[:500]}")

    usage = parsed.get("usage") if isinstance(parsed, dict) else None
    if isinstance(usage, dict) and usage.get("prompt_tokens") is not None:
        normalized = {
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "total_tokens": int(usage.get("total_tokens") or 0),
            "estimated": False,
        }
    else:
        prompt_tokens = estimate_tokens(json.dumps(messages))
        completion_tokens = estimate_tokens(json.dumps(message))
        normalized = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "estimated": True,
        }
    return message, normalized


def call_llm(*, system: str, user: str, api_key: str, base_url: str, model: str, timeout: int = 60) -> str:
    """Content-only wrapper kept for callers that do not need usage."""
    return call_llm_response(
        system=system,
        user=user,
        api_key=api_key,
        base_url=base_url,
        model=model,
        timeout=timeout,
    ).content


def review_code(
    *,
    filename: str,
    code: str = "",
    diff: str | None = None,
    context: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    timeout: int = 60,
) -> ReviewResult:
    """Review code or a diff and return structured findings."""
    if not code and not diff:
        raise ReviewError("Nothing to review: provide code, a diff, or both.")

    key, url, mdl = _get_config(api_key, base_url, model)
    user_prompt = build_user_prompt(filename=filename, code=code, diff=diff, context=context)
    response = call_llm_response(
        system=SYSTEM_PROMPT,
        user=user_prompt,
        api_key=key,
        base_url=url,
        model=mdl,
        timeout=timeout,
    )
    parsed = _extract_json(response.content)
    result = ReviewResult.from_dict(parsed)
    result.usage = response.as_dict()
    return result
