<#
.SYNOPSIS
  Windows equivalent of the Makefile targets.
.EXAMPLE
  ./scripts/dev.ps1 check
  ./scripts/dev.ps1 up
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet('help', 'install', 'up', 'down', 'logs', 'ps', 'api', 'worker', 'migrate', 'migration',
                 'seed', 'smoke', 'lint', 'format', 'typecheck', 'test', 'test-integration', 'check',
                 'e2e', 'mcp-stdio')]
    [string]$Task = 'help',
    # Message for 'migration' or the question for 'smoke', e.g. ./scripts/dev.ps1 smoke "heat pumps"
    [Parameter(Position = 1)]
    [string]$Message = ''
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
    'migrate'          { Invoke-Step 'uv run alembic upgrade head' }
    'migration'        {
        if (-not $Message) { throw 'Usage: ./scripts/dev.ps1 migration "short description"' }
        Invoke-Step "uv run alembic revision --autogenerate -m `"$Message`""
    }
    'seed'             { Invoke-Step 'uv run python -m scripts.seed' }
    'smoke'            { Invoke-Step "uv run python -m scripts.tool_smoke `"$Message`"" }
    'lint'             { Invoke-Step 'uv run ruff check .'; Invoke-Step 'uv run ruff format --check .' }
    'format'           { Invoke-Step 'uv run ruff format .'; Invoke-Step 'uv run ruff check --fix .' }
    'typecheck'        { Invoke-Step 'uv run mypy' }
    'test'             { Invoke-Step 'uv run pytest -m "not integration"' }
    'test-integration' { Invoke-Step 'uv run pytest -m integration' }
    'e2e'              { Invoke-Step './scripts/e2e.ps1'; Invoke-Step 'uv run pytest -m e2e' }
    'mcp-stdio'        { Invoke-Step 'uv run python -m app.mcp_server' }
    'check'            {
        Invoke-Step 'uv run ruff check .'
        Invoke-Step 'uv run ruff format --check .'
        Invoke-Step 'uv run mypy'
        Invoke-Step 'uv run pytest -m "not integration"'
    }
}
