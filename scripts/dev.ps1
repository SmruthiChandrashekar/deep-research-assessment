<#
.SYNOPSIS
  Windows equivalent of the Makefile targets.
.EXAMPLE
  ./scripts/dev.ps1 check
  ./scripts/dev.ps1 up
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet('help', 'install', 'up', 'down', 'logs', 'ps', 'api', 'worker', 'lint', 'format',
                 'typecheck', 'test', 'test-integration', 'check')]
    [string]$Task = 'help'
)

$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')

function Invoke-Step([string]$Command) {
    Write-Host "> $Command" -ForegroundColor DarkGray
    Invoke-Expression $Command
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

switch ($Task) {
    'help'             { Get-Content $PSCommandPath | Select-String "ValidateSet" | ForEach-Object { $_.Line.Trim() } }
    'install'          { Invoke-Step 'uv sync'; Invoke-Step 'uv run pre-commit install' }
    'up'               { Invoke-Step 'docker compose up -d --build' }
    'down'             { Invoke-Step 'docker compose down' }
    'logs'             { Invoke-Step 'docker compose logs -f api worker' }
    'ps'               { Invoke-Step 'docker compose ps' }
    'api'              { Invoke-Step 'uv run uvicorn app.main:create_app --factory --reload --port 8000' }
    'worker'           { Invoke-Step 'uv run python -m app.worker.main' }
    'lint'             { Invoke-Step 'uv run ruff check .'; Invoke-Step 'uv run ruff format --check .' }
    'format'           { Invoke-Step 'uv run ruff format .'; Invoke-Step 'uv run ruff check --fix .' }
    'typecheck'        { Invoke-Step 'uv run mypy' }
    'test'             { Invoke-Step 'uv run pytest -m "not integration"' }
    'test-integration' { Invoke-Step 'uv run pytest -m integration' }
    'check'            {
        Invoke-Step 'uv run ruff check .'
        Invoke-Step 'uv run ruff format --check .'
        Invoke-Step 'uv run mypy'
        Invoke-Step 'uv run pytest -m "not integration"'
    }
}
