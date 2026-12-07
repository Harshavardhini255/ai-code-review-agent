# Open the local web UI without typing PYTHONPATH.
#
#   .\ui.ps1
#   .\ui.ps1 -Port 9000
#   .\ui.ps1 -Model openai/gpt-oss-120b
#
# Ctrl+C in this window stops the server.

param(
    [int]$Port = 8765,
    [string]$Model,
    [switch]$NoBrowser,
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest
)

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:PYTHONPATH = Join-Path $here "src"

$argsList = @("-m", "ai_code_review_agent", "serve", "--port", "$Port")
if ($Model) { $argsList += @("--model", $Model) }
if (-not $NoBrowser) { $argsList += "--open" }
$argsList += $Rest

& python @argsList
exit $LASTEXITCODE
