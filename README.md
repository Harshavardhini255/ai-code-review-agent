# AI Code Review Agent

[![AI code review](https://github.com/Harshavardhini255/ai-code-review-agent/actions/workflows/code-review.yml/badge.svg)](https://github.com/Harshavardhini255/ai-code-review-agent/actions/workflows/code-review.yml)
[![PyPI](https://img.shields.io/pypi/v/aicr-review.svg)](https://pypi.org/project/aicr-review/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)

An AI-powered CLI and agent toolkit that automatically reviews code and reports potential problems, including broken callers outside the diff.

It checks for:
- Coding mistakes and bugs
- Incorrect function calls (wrong names, arguments, or return usage)
- Missing conditions and edge cases
- Errors caused by changes in other parts of the program (diff-aware review)
- Security and logic issues
- Hardcoded passwords, API keys, and other secrets
- SQL/command injection and unsafe query building
- Weak authentication or authorization
- Unsafe input handling and missing validation
- Sensitive data exposure (secrets/PII leaks, plaintext secrets)
- Performance problems with a concrete cost and Big-O explanation (list membership in loops, nested scans, repeated work, N+1 queries, unnecessary copies; set/dict lookup suggestions)
- Resource management leaks (files, database connections, cursors, and sockets without cleanup)

Repeated reports of the same root cause are collapsed into one finding, keeping the highest severity.

## How it works

For a diff review, the agent does more than forward the patch:

1. It parses the unified diff's `@@` hunks to get the changed line ranges.
2. It parses the touched files with Python's `ast` module and finds the functions and methods those lines belong to.
3. It builds a call graph for the project (`ast` again, resolving direct imports) and finds the functions that call the changed ones.
4. It sends the diff plus only those changed functions and their callers to the LLM — not the whole repository.
5. The model returns structured findings (severity, file:line, issue, evidence, suggestion). Caller bugs are reported with the caller's own location, which is never part of the diff.

The agent uses any **OpenAI-compatible Chat Completions API** (OpenAI, Azure OpenAI-compatible endpoints, local servers like Ollama/vLLM with a compatible API, etc.).

`aicr review <file>` still reviews a single file. `aicr diff` uses the impact pipeline by default, `--mode diff` gives you the old diff-only behaviour, and `aicr compare` runs all three strategies side by side so the cost/benefit is measured rather than assumed.

## Agents, MCP and Google ADK

The pipeline is also exposed as a small **toolbox**, so an agent can decide when to load a diff, inspect its blast radius, and review it instead of receiving one hard-coded prompt. The CLI, web UI, MCP server and ADK agent all call the same functions in `toolbox.py`.

| Tool | What it does |
|---|---|
| `load_diff` | Load a `.diff`/`.patch` file or the project's git changes |
| `analyze_impact` | AST + call graph: changed functions, callers, token sizes |
| `read_file` | Read a file or line range, bounded to the project root |
| `review_diff` | Structured review with `diff`, `full` or `smart` context |
| `compare_modes` | Run all three strategies and compare findings, tokens, seconds |

### Model Context Protocol server

```powershell
pip install -e ".[mcp]"
python -m ai_code_review_agent.mcp_server   # stdio, for desktop clients
aicr mcp --transport streamable-http        # HTTP transport
```

A desktop client config looks like this (adjust the path and key):

```json
{
  "mcpServers": {
    "aicr": {
      "command": "python",
      "args": ["-m", "ai_code_review_agent.mcp_server"],
      "env": {
        "PYTHONPATH": "C:\\Users\\Dell\\ai-code-review-agent\\src",
        "AICR_API_KEY": "your-key",
        "AICR_BASE_URL": "https://api.groq.com/openai/v1",
        "AICR_MODEL": "openai/gpt-oss-120b"
      }
    }
  }
}
```

The server exposes the five tools above; the docstrings and type hints in `toolbox.py` become the MCP schemas.

### Google ADK agent

```powershell
pip install -e ".[adk]"
adk run src/ai_code_review_agent/agent.py     # ADK's own runner
adk web src/ai_code_review_agent              # ADK web UI
aicr adk "Review the current diff"            # one-shot from this CLI
```

`agent.py` builds an `LlmAgent` with the five toolbox functions as ADK `FunctionTool`s. Gemini models use `GOOGLE_API_KEY`; other providers go through ADK's LiteLLM adapter, for example `AICR_ADK_MODEL=groq/openai/gpt-oss-120b`.

### Tool-calling agent (no extra SDK)

```powershell
aicr agent "Load examples/impact_case/change.diff, analyze its impact, and explain which caller breaks" --root .
aicr agent "Review the current git diff" --root . --format json
aicr agent "Review the last commit" --root . --base HEAD~1
```

This runs a provider-native tool-calling loop over any OpenAI-compatible endpoint: the model chooses a tool, the loop returns its JSON result, and the model continues until it has an answer. `--max-steps` bounds the loop (default 6). It uses the same `AICR_*` configuration as the CLI and needs no optional package.

With `--base`, the diff is loaded server-side by `analyze_impact`, `review_diff` and `compare_modes` instead of being copied through the conversation, so a large commit can still be reviewed. `load_diff` returns a clean-tree hint (`base='HEAD~1'` or `origin/main`) and marks oversized patches `too_large` with a preview rather than flooding the model context.

Inspect the schemas the agents see:

```powershell
aicr tools
```

> If a host blocks LiteLLM's native DLL, `aicr adk` prints a clear error; use `aicr agent`, or point ADK at Gemini with `GOOGLE_API_KEY`.

## Sample output

```
$ aicr review examples/buggy.py

========================================================================
AI CODE REVIEW REPORT
========================================================================
Target: examples/buggy.py
Verdict: REQUEST_CHANGES

Findings (2):
------------------------------------------------------------------------
1. [HIGH] [bug] examples/buggy.py:7-12
   Issue: add_item uses a mutable default argument (items=[]), so the
          same list is reused across calls.
   Suggestion: use items=None, then create a new list inside the function.

2. [HIGH] [logic] examples/buggy.py:14-19
   Issue: average_rating skips the last item and divides by zero on input.
   Suggestion: iterate the whole list and guard the empty case.
------------------------------------------------------------------------
Totals: high=2, medium=0, low=0, total=2
```

Exit code `1` means "changes requested" — useful in scripts and CI.

## Project structure

```
ai-code-review-agent/
  pyproject.toml
  .env.example
  src/ai_code_review_agent/
    cli.py        # CLI entry point (aicr)
    impact.py     # diff hunks -> AST functions -> call graph -> context
    modes.py      # diff / full / smart review modes + comparison
    reviewer.py   # LLM call + response parsing
    prompts.py    # Review prompt
    git_utils.py  # Git diff helpers
    webui.py      # Local web UI (aicr serve)
    toolbox.py    # shared agent tools (load, impact, review, compare)
    budget.py     # prompt budget + diff chunking for large reviews
    mcp_server.py # Model Context Protocol server
    agent.py      # Google ADK LlmAgent
    tool_agent.py # provider-native tool-calling agent loop
  examples/
    impact_case/  # demo service where the bug is in a caller
  evals/
    cases.py
    run_eval.py
  tests/
    test_impact.py
    test_modes.py
    test_reviewer.py
    test_webui.py
```

## Requirements

- Python 3.10+
- An API key for an OpenAI-compatible LLM endpoint

No third-party Python packages are required (the CLI uses the standard library).

## Install

```powershell
# from PyPI
pip install aicr-review

# or straight from GitHub
pip install "git+https://github.com/Harshavardhini255/ai-code-review-agent.git"

# or download the wheel from the latest release
pip install https://github.com/Harshavardhini255/ai-code-review-agent/releases/latest/download/aicr_review-0.6.0-py3-none-any.whl
```

Docker (no Python needed):

```powershell
docker run --rm -e AICR_API_KEY=your_key -v "${PWD}:/work" -w /work `
  ghcr.io/harshavardhini255/ai-code-review-agent aicr review app.py
```

> On Windows, if an Application Control policy blocks the generated `aicr.exe`, use
> `python -m ai_code_review_agent ...` instead — same commands, no launcher.

## Setup (Windows / PowerShell)

```powershell
cd C:\Users\Dell\ai-code-review-agent

# (optional) create a virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# install the CLI
pip install -e .

# configure your API key
Copy-Item .env.example .env
# then edit .env and set AICR_API_KEY
```

Environment variables (or `.env` in the working directory):

| Variable | Description | Default |
|---|---|---|
| `AICR_API_KEY` | API key (also falls back to `OPENAI_API_KEY`) | required |
| `AICR_BASE_URL` | OpenAI-compatible base URL | `https://api.openai.com/v1` |
| `AICR_MODEL` | Model name | `gpt-4o-mini` |
| `AICR_MAX_PROMPT_TOKENS` | Prompt budget per review call; large diffs are chunked or trimmed to fit | 7000 on Groq, 24000 otherwise |
| `AICR_REASONING_EFFORT` | Reasoning budget for models that expose one (`low`, `medium`, `high`) | `low` on Groq/gpt-oss, unset otherwise |

## Usage

### Review a file

```powershell
aicr review path\to\file.py
```

Include the file's git diff for change-aware review (helps catch regressions):

```powershell
aicr review path\to\file.py --with-diff
```

Pass extra context (e.g., a related file the change depends on):

```powershell
aicr review path\to\file.py --with-diff --context path\to\related_file.py
```

### Review git changes (diff)

```powershell
# unstaged changes (falls back to staged if none)
aicr diff

# staged changes only
aicr diff --staged

# limit to one file
aicr diff --path src\app.py

# the three context strategies
aicr diff                          # smart (default): diff + changed functions + callers
aicr diff --mode diff              # diff only
aicr diff --mode full              # entire project source
```

Large diffs are split by file (then by hunk) into chunks that fit the prompt budget, reviewed, and merged; `usage.chunks` reports how many calls ran and `truncated` flags any trimmed context. If one chunk fails, the rest still report and `usage.errors` lists the failure. Set `AICR_MAX_PROMPT_TOKENS` to match your provider's window.

### Review a GitHub pull request by URL

```powershell
python -m ai_code_review_agent review-pr https://github.com/owner/repo/pull/123
python -m ai_code_review_agent review-pr https://github.com/owner/repo/pull/123 --mode diff
python -m ai_code_review_agent review-pr https://github.com/owner/repo/pull/123 --post-comment
```

It fetches the PR's `.diff`, then runs the same impact-aware review pipeline. Use `--root` to point at a local checkout so the call graph can find callers; without it the current folder is used. `--post-comment` needs `GITHUB_TOKEN` or `GH_TOKEN` with permission to comment on that repo. The `review` GitHub Action also posts its report to the PR automatically.

### Impact-aware reviews

A diff cannot show that a caller now passes the wrong thing. `aicr impact` shows what the changed lines touch without spending an API call:

```powershell
aicr impact --base origin/main
aicr impact --diff-file examples\impact_case\change.diff --root examples\impact_case
```

```
IMPACT ANALYSIS
========================================================================
Changed functions (1):
  display_name                     service.py:1-5

Impacted callers (1):
  caller.py:5     greet -> display_name

Files pulled into context: service.py, caller.py
Patch: ~94 tokens
Smart context: ~142 tokens (prompt ~236)
Full codebase: ~688 tokens (prompt ~782)
```

`examples/impact_case/` is a small service with one planted contract break: `display_name` starts returning `None`, and `caller.py` concatenates the result without checking. `aicr compare` runs the same patch through all three strategies:

```powershell
aicr compare --diff-file examples\impact_case\change.diff --root examples\impact_case
```

```
Analyzed 1 changed function(s) and 1 caller(s).

mode   findings  high caller bug prompt tokens  seconds   context
-----------------------------------------------------------------
diff          1     0         no           757     2.33         0
full          1     1        yes          1462     2.94      2750
smart         1     1        yes           911     1.59       570

caller bug = a finding is located in a caller file, which is never part of the diff.
```

That is one real run against a Groq-hosted `openai/gpt-oss-120b`; the model is not deterministic, so treat the numbers as a single measurement, not a constant. The useful signal is the shape: `full` and `smart` both reach the caller, `diff` does not, and `smart` buys the caller context for fewer tokens than sending the codebase. `--format json` returns the same table for scripts.

### Output formats

```powershell
# human-readable report (default)
aicr review src\app.py

# JSON (useful for CI/scripts)
aicr review src\app.py --format json
```

### Useful options

```powershell
aicr review src\app.py --model gpt-4o --base-url https://api.openai.com/v1
aicr review src\app.py --api-key YOUR_KEY
```

### Web UI

Prefer clicking to typing? The same review pipeline also runs behind a small local page:

```powershell
aicr serve --open
```

That prints `http://localhost:8765/` and opens it. Paste code, press **Review** (or Ctrl+Enter), and findings appear beside it. Nothing is uploaded anywhere except the model call you already configured, and the server listens on `127.0.0.1` only.

The left pane has two modes: **file** for pasting source, **diff** for a `git diff` patch. You can also drag a file onto the pane or use **open**; `.diff`/`.patch` files switch to diff mode on their own. The draft survives a refresh, and **clear** wipes it. While a review runs, the status line counts the elapsed seconds.

In diff mode two extra actions appear next to **Review**:

- **impact** runs the same diff → AST → call graph pipeline as `aicr impact` and lists the changed functions, their callers (with the caller's code), and the estimated patch / smart / full token sizes. It does not spend an API call.
- **compare 3 modes** reviews the same patch with diff-only, full-codebase and smart context, then shows the table: findings, high severity, whether the caller bug was caught, prompt tokens, and seconds.

Both use an optional **project root**. Leave it empty to use the directory where you started the server, or paste the repository path the diff belongs to.

On the right, findings can be filtered by severity, **copy as markdown** puts the whole report on your clipboard formatted for a PR comment, and clicking a location copies it.

Useful flags:

```powershell
aicr serve --port 9000        # different port
aicr serve --host 0.0.0.0     # expose on the network - see the warning
aicr serve --model openai/gpt-oss-120b
```

Public deployments can set:

| Variable | Purpose |
| --- | --- |
| `AICR_WEB_PASSWORD` | Basic-auth gate for the page and API. `/api/health` stays public. |
| `AICR_WEB_RATE_PER_MINUTE` | Per-client request limit. Defaults to `20` when bound to a non-loopback host, `0` locally. |
| `AICR_WEB_DAILY_LIMIT` | Daily model-call cap for review and compare. Defaults to `100` on public hosts, `0` locally. |
| `AICR_HISTORY_FILE` | Optional JSONL file for review history. Enables the **history** button and `/api/history`. |

The history stores verdict, summary, counts and timestamp only. It never stores the submitted code or diff.

From Docker:

```powershell
docker run --rm -p 8765:8765 -e AICR_API_KEY=your_key `
  ghcr.io/harshavardhini255/ai-code-review-agent serve --host 0.0.0.0
```

## Example output

```
AI CODE REVIEW REPORT
Target: src/calculator.py
Verdict: REQUEST_CHANGES

Summary:
The divide function does not handle division by zero and will raise at runtime.

Findings (1):
----------------------------------------------------------------------
1. [HIGH] [missing-condition] src/calculator.py: divide()
   Issue: Division by zero is not handled.
   Evidence: return a / b
   Suggestion: Check for b == 0 and raise a clear error or return a safe value.
----------------------------------------------------------------------
Totals: high=1, medium=0, low=0, total=1
```

## Exit codes

- `0` - no blocking issues (`approve` / `comment`)
- `1` - issues found that request changes
- `2` - tool/config error (missing key, file not found, API error)

## Running tests

No dependencies needed:

```powershell
python tests/run_tests.py
```

Or with pytest, if you have it:

```powershell
python -m pip install pytest
python -m pytest -q
```

## Accuracy check

`evals/` contains 8 small files with planted bugs and 4 files that are actually fine. The runner scores how many bugs it catches and how often it invents findings on clean code:

```powershell
python evals\run_eval.py
```

```
ok    mutable-default      bug    mutable, default, argument
ok    off-by-one           bug    last, excludes, range
...
ok    argparse-cli         clean  clean

recall            8/8  100%
clean files kept  4/4  100%
false positives   0/4  0%
```

Useful flags:

```powershell
python evals\run_eval.py --name empty-division   # one case
python evals\run_eval.py --json                  # machine-readable
python evals\run_eval.py --delay 2               # gentler on free tiers
python evals\run_eval.py --min-recall 0.8 --max-fp 0.1
```

Exit code `1` means the run fell below the thresholds, so a prompt change that trades recall for fewer findings (or the reverse) shows up as a number instead of a vibe. The `Accuracy eval` workflow runs the same thing weekly and on demand.

Two notes from using it:

- The model is not deterministic at `temperature=0.1`. One run can flag something the next run doesn't; judge thresholds over a few runs, not one.
- Its first run exposed two real gaps: no retry on `429` (fixed with backoff that honours `Retry-After`) and speculative "add error handling" findings on clean files (fixed in the system prompt).

## Notes / limitations

- Review quality depends on the model you configure.
- The agent reviews the code you provide; it does not execute it.
- The call graph is static. Calls through variables, `getattr`, dynamic dispatch, and monkeypatching are not resolved, so a caller can be missed. Tests are not scanned as callers to keep the context focused.
- Long caller lists are capped (40) and the context is budgeted to about 24k characters, so a very large blast radius is a subset, not a dump. Functions whose lines are entirely added in the diff are listed but not re-sent, since the patch already contains them.
- If the patch itself is larger than the model's per-request limit, no context strategy fits. Split the review with `--path` or use a model with a larger window; `aicr impact` prints the estimated size before you spend a call.
- Full-codebase mode stops at roughly 180k characters of source; check the token count before using it on a large repository.
- For large files/diffs, consider reviewing specific files to stay within model context limits.
- Treat API keys as secrets; do not commit `.env`.
