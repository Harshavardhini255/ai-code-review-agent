def test_adk_agent_wires_the_toolbox():
    try:
        import google.adk  # noqa: F401
    except ImportError:
        return  # optional extra; core tests still run without it

    from ai_code_review_agent.agent import build_agent

    # A bare Gemini model id keeps this test offline: no provider call is made
    # while constructing the agent.
    agent = build_agent(model="gemini-2.0-flash")

    assert agent.name == "aicr_reviewer"
    names = {getattr(tool, "name", "") for tool in agent.tools}
    assert {"load_diff", "analyze_impact", "read_file", "review_diff", "compare_modes"} <= names
    assert agent.instruction
