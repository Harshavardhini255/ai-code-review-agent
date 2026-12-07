"""AI Code Review Agent - automated code review powered by an LLM."""

from __future__ import annotations

import re
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

__all__ = ["__version__"]

DIST_NAME = "aicr-review"
_VERSION_RE = re.compile(r'^\s*version\s*=\s*"([^"]+)"', re.MULTILINE)


def _source_version() -> str | None:
    """Read the version from pyproject.toml when running from a checkout."""
    for parent in Path(__file__).resolve().parents:
        pyproject = parent / "pyproject.toml"
        if not pyproject.is_file():
            continue
        try:
            text = pyproject.read_text(encoding="utf-8")
        except OSError:
            continue
        if DIST_NAME not in text:
            continue
        match = _VERSION_RE.search(text)
        if match:
            return match.group(1)
    return None


def _resolve_version() -> str:
    try:
        # Single source of truth: the version recorded by the installer.
        return version(DIST_NAME)
    except PackageNotFoundError:
        return _source_version() or "0.0.0+unknown"


__version__ = _resolve_version()
