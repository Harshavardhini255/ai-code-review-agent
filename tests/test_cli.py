from ai_code_review_agent.cli import build_parser


def test_diff_defaults_to_smart_mode():
    args = build_parser().parse_args(["diff"])
    assert args.mode == "smart"
    assert args.root is None


def test_impact_accepts_a_saved_patch():
    args = build_parser().parse_args(["impact", "--diff-file", "change.diff", "--root", "examples/impact_case"])
    assert args.diff_file == "change.diff"
    assert args.root == "examples/impact_case"
    assert args.depth == 1


def test_compare_defaults_to_all_three_modes():
    args = build_parser().parse_args(["compare"])
    assert args.modes == "diff,full,smart"


def test_diff_mode_can_be_disabled():
    args = build_parser().parse_args(["diff", "--mode", "diff"])
    assert args.mode == "diff"


def test_agent_commands_parse():
    agent = build_parser().parse_args(
        ["agent", "review the current diff", "--base", "HEAD~1"]
    )
    assert agent.func.__name__ == "cmd_agent"
    assert agent.max_steps == 6
    assert agent.root == "."
    assert agent.base == "HEAD~1"

    adk = build_parser().parse_args(["adk", "review the diff"])
    assert adk.func.__name__ == "cmd_adk"

    mcp = build_parser().parse_args(["mcp"])
    assert mcp.transport == "stdio"

    tools = build_parser().parse_args(["tools"])
    assert tools.func.__name__ == "cmd_tools"
