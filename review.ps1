# Review a file, or your git changes, without typing PYTHONPATH.
#
#   .\review.ps1 examples\buggy.py
#   .\review.ps1 C:\path\to\file.py -Timeout 300
#   .\review.ps1 -Diff
#   .\review.ps1 -Diff -Path src\app.py
#
# Exit code 1 means "issues found" (not a crash).

param(
    [string]$Path,
    [switch]$Diff,
    [int]$Timeout = 120,
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest
)

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:PYTHONPATH = Join-Path $here "src"

if ($Diff) {
    $argsList = @("-m", "ai_code_review_agent", "diff", "--timeout", "$Timeout")
    if ($Path) { $argsList += @("--path", $Path) }
} else {
    if (-not $Path) {
        Write-Host "Usage: .\review.ps1 <file> [-Timeout 120]   or   .\review.ps1 -Diff" -ForegroundColor Yellow
        exit 2
    }
    $argsList = @("-m", "ai_code_review_agent", "review", $Path, "--timeout", "$Timeout")
}

$argsList += $Rest
& python @argsList
exit $LASTEXITCODE
