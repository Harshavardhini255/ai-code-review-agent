"""Prompt budgeting and diff chunking.

A single review request has to fit the provider's token window. Groq's free
tier, for example, rejects a request above 8k tokens with HTTP 413 before the
model runs. Instead of forwarding an arbitrarily large diff and failing, this
module:

- estimates the prompt size with the same template the reviewer uses,
- splits a large diff by file (and then by hunk),
- packs the pieces into chunks that fit,
- trims the extra context only when it cannot fit.

The review loop in :mod:`modes` uses these helpers. Nothing here calls a model.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .impact import estimate_tokens
from .prompts import SYSTEM_PROMPT, build_user_prompt

DEFAULT_PROMPT_TOKENS = 24_000
GROQ_PROMPT_TOKENS = 7_000
MIN_PROMPT_TOKENS = 1_200
COMPLETION_RESERVE = 1_000
SAFETY_FACTOR = 1.15
MAX_CHUNKS = 12

ENV_PROMPT_TOKENS = "AICR_MAX_PROMPT_TOKENS"


def prompt_budget(explicit: int | None = None) -> int:
    """Token budget for one prompt, including the completion reserve.

    Precedence: explicit argument, `AICR_MAX_PROMPT_TOKENS`, a conservative
    default for Groq's free tier, then a generous default for larger models.
    """
    if explicit is not None and explicit > 0:
        return explicit

    raw = os.environ.get(ENV_PROMPT_TOKENS, "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError as exc:
            raise ValueError(f"{ENV_PROMPT_TOKENS} must be an integer, got {raw!r}.") from exc
        if value < MIN_PROMPT_TOKENS:
            raise ValueError(f"{ENV_PROMPT_TOKENS} must be at least {MIN_PROMPT_TOKENS}.")
        return value

    base = (os.environ.get("AICR_BASE_URL") or "").lower()
    if "groq" in base:
        return GROQ_PROMPT_TOKENS
    return DEFAULT_PROMPT_TOKENS


def estimate_prompt_tokens(
    *,
    filename: str,
    diff: str = "",
    context: str | None = None,
    code: str = "",
) -> int:
    """Estimate system + user prompt + completion reserve for one call."""
    user = build_user_prompt(filename=filename, code=code, diff=diff, context=context)
    return estimate_tokens(SYSTEM_PROMPT) + estimate_tokens(user) + COMPLETION_RESERVE


def content_token_budget(prompt_tokens: int, filename: str) -> int:
    """Tokens available for diff + context after the fixed template overhead."""
    overhead = estimate_prompt_tokens(filename=filename, diff="", context="")
    available = prompt_tokens - overhead
    # Code tokenizes a little denser than the len/4 estimate, and providers
    # count the completion too. Keep a safety margin instead of riding the edge.
    return max(300, int(available / SAFETY_FACTOR))


def trim_to_tokens(text: str, max_tokens: int, *, marker: str = "context") -> tuple[str, bool]:
    """Keep the head and tail of `text` within `max_tokens`, with a marker."""
    if not text:
        return "", False
    max_chars = max(200, int(max_tokens * 4))
    if len(text) <= max_chars:
        return text, False
    head_chars = int(max_chars * 0.75)
    tail_chars = int(max_chars * 0.15)
    omitted = len(text) - head_chars - tail_chars
    trimmed = (
        text[:head_chars]
        + f"\n\n[... {omitted} characters of {marker} omitted to fit the model limit ...]\n\n"
        + (text[-tail_chars:] if tail_chars else "")
    )
    return trimmed, True


def split_diff_by_file(diff: str) -> list[str]:
    """Split a unified diff at its ``diff --git`` boundaries."""
    blocks: list[str] = []
    current: list[str] = []
    for line in diff.splitlines(keepends=True):
        if line.startswith("diff --git ") and current:
            blocks.append("".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        blocks.append("".join(current))
    return blocks or ([diff] if diff else [])


@dataclass
class ChunkPlan:
    chunks: list[str]
    truncated: bool = False


def _split_block_by_hunks(block: str, max_tokens: int) -> tuple[list[str], bool]:
    """Split one file's diff at hunk headers, repeating the file header."""
    lines = block.splitlines(keepends=True)
    first_hunk = next((index for index, line in enumerate(lines) if line.startswith("@@")), None)
    if first_hunk is None:
        trimmed, changed = trim_to_tokens(block, max_tokens, marker="diff")
        return [trimmed], changed

    header = "".join(lines[:first_hunk])
    hunks: list[str] = []
    current: list[str] = []
    for line in lines[first_hunk:]:
        if line.startswith("@@") and current:
            hunks.append("".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        hunks.append("".join(current))

    pieces: list[str] = []
    current_hunks: list[str] = []
    size = estimate_tokens(header)
    truncated = False
    for hunk in hunks:
        hunk_tokens = estimate_tokens(hunk)
        if hunk_tokens > max_tokens:
            if current_hunks:
                pieces.append(header + "".join(current_hunks))
                current_hunks = []
                size = estimate_tokens(header)
            trimmed, changed = trim_to_tokens(hunk, max_tokens, marker="hunk")
            truncated = truncated or changed
            pieces.append(header + trimmed)
            continue
        if current_hunks and size + hunk_tokens > max_tokens:
            pieces.append(header + "".join(current_hunks))
            current_hunks = []
            size = estimate_tokens(header)
        current_hunks.append(hunk)
        size += hunk_tokens
    if current_hunks:
        pieces.append(header + "".join(current_hunks))
    return pieces or [header], truncated


def plan_diff_chunks(diff: str, max_tokens: int, *, max_chunks: int = MAX_CHUNKS) -> ChunkPlan:
    """Pack a diff into chunks no larger than `max_tokens`."""
    max_tokens = max(200, max_tokens)
    blocks = split_diff_by_file(diff)
    expanded: list[str] = []
    truncated = False

    for block in blocks:
        if estimate_tokens(block) <= max_tokens:
            expanded.append(block)
            continue
        pieces, piece_truncated = _split_block_by_hunks(block, max_tokens)
        truncated = truncated or piece_truncated
        expanded.extend(pieces)

    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for block in expanded:
        block_tokens = estimate_tokens(block)
        if current and size + block_tokens > max_tokens:
            chunks.append("".join(current))
            current = [block]
            size = block_tokens
        else:
            current.append(block)
            size += block_tokens
    if current:
        chunks.append("".join(current))

    if len(chunks) > max_chunks:
        omitted = len(chunks) - max_chunks
        chunks = chunks[:max_chunks]
        chunks[-1] += f"\n\n[... {omitted} diff chunk(s) omitted to cap the review ...]\n"
        truncated = True

    return ChunkPlan(chunks=chunks or [diff], truncated=truncated)
