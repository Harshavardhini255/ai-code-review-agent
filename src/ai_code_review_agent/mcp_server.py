"""Model Context Protocol server for the aicr review toolbox.

Any MCP client (Claude Desktop, Cursor, VS Code, an ADK agent, etc.) can
discover and call these tools over stdio:

    analyze_impact  diff -> changed functions, callers, token sizes
    review_diff     diff -> structured findings, with a context mode
    compare_modes   diff -> diff-only vs full vs smart comparison

Run it with:

    python -m ai_code_review_agent.mcp_server

The server is a thin adapter: the tool bodies live in :mod:`toolbox` and are
the same functions the CLI and web UI call.
"""

from __future__ import annotations

import argparse

from . import __version__
from .toolbox import analyze_impact, compare_modes, load_diff, read_file, review_diff

INSTRUCTIONS = """\
You are a code review assistant with tools for Python projects.

Workflow:
1. Call analyze_impact first to see which functions a diff changes and who calls them.
2. Call review_diff with mode="smart" to review the patch plus that impacted context.
3. Call compare_modes when the user wants evidence about context cost or missed caller bugs.

Always pass the project root that contains the Python files the diff refers to.
Report findings with the file and line number the tool returns; never invent a location.
"""


def build_server():
    """Create the MCP server with the review toolbox registered."""
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise SystemExit(
            "The MCP server needs the 'mcp' extra. Install it with: pip install -e .[mcp]"
        ) from exc

    server = MCPServer(
        name="aicr-review",
        version=__version__,
        instructions=INSTRUCTIONS,
    )
    # The docstrings and type hints on these functions become the MCP tool
    # descriptions and input schemas.
    server.tool()(load_diff)
    server.tool()(analyze_impact)
    server.tool()(read_file)
    server.tool()(review_diff)
    server.tool()(compare_modes)
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="aicr-mcp",
        description="MCP server exposing the aicr review toolbox.",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="MCP transport (default: stdio, which is what desktop clients use)",
    )
    args = parser.parse_args(argv)
    build_server().run(transport=args.transport)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
