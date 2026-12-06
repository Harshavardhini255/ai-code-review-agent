"""AI Code Review Agent - automated code review powered by an LLM."""

from importlib.metadata import PackageNotFoundError, version

__all__ = ["__version__"]

try:
    # Single source of truth: the version recorded by the installer.
    __version__ = version("aicr-review")
except PackageNotFoundError:  # running from an uninstalled source checkout
    __version__ = "0.0.0+unknown"
