param(
    [string]$DefaultModel = "",
    [string]$CliBin = "",
    [ValidateRange(1, 86400)][int]$ToolTimeoutSec = 1800,
    [switch]$SkipSync,
    [switch]$SkipAntigravity,
    [switch]$SkipCodex
)

$ErrorActionPreference = "Stop"
$RepoRoot = $PSScriptRoot

Push-Location $RepoRoot
try {
    if (-not $SkipSync) {
        if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
            throw "uv is required to sync the Python environment. Install uv from https://docs.astral.sh/uv/ or run with -SkipSync if .venv already exists."
        }
        Write-Host "==> Syncing Python environment with uv..."
        & uv sync --locked
        if ($LASTEXITCODE -ne 0) { throw "uv sync failed (exit code $LASTEXITCODE)." }
    }

    $PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $PythonExe)) {
        throw "Virtual environment Python not found at $PythonExe."
    }

    $SetupArgs = @("-m", "qoder_worker.installer", "install")
    if ($PSBoundParameters.ContainsKey("ToolTimeoutSec")) { $SetupArgs += @("--tool-timeout-sec", "$ToolTimeoutSec") }
    if ($DefaultModel) { $SetupArgs += @("--default-model", $DefaultModel) }
    if ($CliBin) { $SetupArgs += @("--cli-bin", $CliBin) }
    if ($SkipAntigravity) { $SetupArgs += "--skip-antigravity" }
    if ($SkipCodex) { $SetupArgs += "--skip-codex" }

    Write-Host "==> Installing qoder-worker into Antigravity and Codex..."
    & $PythonExe @SetupArgs
    if ($LASTEXITCODE -ne 0) { throw "Installer failed (exit code $LASTEXITCODE)." }
} finally {
    Pop-Location
}
