param(
    [switch]$SkipAntigravity,
    [switch]$SkipCodex
)

$ErrorActionPreference = "Stop"
$RepoRoot = $PSScriptRoot
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $PythonExe)) {
    throw "Virtual environment Python not found at $PythonExe."
}

$SetupArgs = @("-m", "qoder_worker.installer", "uninstall")
if ($SkipAntigravity) { $SetupArgs += "--skip-antigravity" }
if ($SkipCodex) { $SetupArgs += "--skip-codex" }

& $PythonExe @SetupArgs
if ($LASTEXITCODE -ne 0) { throw "Uninstall failed (exit code $LASTEXITCODE)." }
