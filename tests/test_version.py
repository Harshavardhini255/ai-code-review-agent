import re
from pathlib import Path

from ai_code_review_agent import __version__


def test_version_matches_pyproject():
    """The reported version must never drift from the packaged one."""
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    match = re.search(r'^\s*version\s*=\s*"([^"]+)"', pyproject.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, "pyproject.toml has no version"
    assert __version__ == match.group(1)


def test_version_is_not_placeholder():
    assert __version__ and __version__ != "0.0.0+unknown"
    assert __version__[0].isdigit()
