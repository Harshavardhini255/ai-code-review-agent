# AI Code Review Agent

[![AI code review](https://github.com/Harshavardhini255/ai-code-review-agent/actions/workflows/code-review.yml/badge.svg)](https://github.com/Harshavardhini255/ai-code-review-agent/actions/workflows/code-review.yml)
[![PyPI](https://img.shields.io/pypi/v/aicr-review.svg)](https://pypi.org/project/aicr-review/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)

An AI-powered CLI that automatically reviews code and reports potential problems.

It checks for:
- Coding mistakes and bugs
- Incorrect function calls (wrong names, arguments, or return usage)
- Missing conditions and edge cases
- Errors caused by changes in other parts of the program (diff-aware review)
- Security and logic issues

## How it works

1. You point the agent at a source file or a git diff.
2. The agent sends the code (and diff, when available) to an LLM with a code-review prompt.
3. The model returns structured findings (severity, location, issue, evidence, suggestion).
4. The CLI prints a readable report or JSON.

The agent uses any **OpenAI-compatible Chat Completions API** (OpenAI, Azure OpenAI-compatible endpoints, local servers like Ollama/vLLM with a compatible API, etc.).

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
    reviewer.py   # LLM call + response parsing
    prompts.py    # Review prompt
    git_utils.py  # Git diff helpers
    webui.py      # Local web UI (aicr serve)
  tests/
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
pip install https://github.com/Harshavardhini255/ai-code-review-agent/releases/latest/download/aicr_review-0.5.0-py3-none-any.whl
```

Docker (no Python needed):

```powershell
docker run --rm -e AICR_API_KEY=your_key -v "${PWD}:/work" -w /work `
  ghcr.io/harshavardhini255/ai-code-review-agent review app.py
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
```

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

The left pane has two modes: **file** for pasting source, **diff** for a `git diff` patch (same prompt path as the `aicr diff` command). You can also drag a file onto the pane or use **open**; `.diff`/`.patch` files switch to diff mode on their own. The draft survives a refresh, and **clear** wipes it. While a review runs, the status line counts the elapsed seconds.

On the right, findings can be filtered by severity, **copy as markdown** puts the whole report on your clipboard formatted for a PR comment, and clicking a location copies it.

Useful flags:

```powershell
aicr serve --port 9000        # different port
aicr serve --host 0.0.0.0     # expose on the network - see the warning
aicr serve --model openai/gpt-oss-120b
```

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
- For large files/diffs, consider reviewing specific files to stay within model context limits.
- Treat API keys as secrets; do not commit `.env`.
