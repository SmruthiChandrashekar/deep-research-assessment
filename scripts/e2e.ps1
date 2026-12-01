# End-to-end check of a running stack (PowerShell version of scripts/e2e.sh):
# health, submit, poll, result, trace, compare, metrics and MCP.
#
#   docker compose up -d --build; ./scripts/e2e.ps1
#   ./scripts/e2e.ps1 -BaseUrl http://localhost:8000 -ApiKey $env:API_KEY
param(
    [string]$BaseUrl = 'http://localhost:8000',
    [string]$ApiKey = '',
    [int]$TimeoutSeconds = 600
)
$ErrorActionPreference = 'Stop'
$headers = @{}
if ($ApiKey) { $headers['X-API-Key'] = $ApiKey }

function Pass([string]$Message) { Write-Host "  ok   $Message" -ForegroundColor Green }
function Fail([string]$Message) { Write-Host "  FAIL $Message" -ForegroundColor Red; exit 1 }
function Invoke-Api([string]$Method, [string]$Path, $Body = $null) {
    # A 429 from the gateway's rate limit is retried after its Retry-After.
    for ($attempt = 1; ; $attempt++) {
        try {
            $params = @{ Method = $Method; Uri = "$BaseUrl$Path"; Headers = $headers }
            if ($null -ne $Body) { $params.ContentType = 'application/json'; $params.Body = ($Body | ConvertTo-Json -Depth 5) }
            return Invoke-RestMethod @params
        } catch {
            $response = $_.Exception.Response
            if ($null -eq $response -or $response.StatusCode.value__ -ne 429 -or $attempt -ge 6) { throw }
            $wait = [int]($response.Headers['Retry-After'])
            Start-Sleep -Seconds ([Math]::Max($wait, 1))
        }
    }
}
function Get-Api([string]$Path) { Invoke-Api 'GET' $Path }
function Post-Api([string]$Path, $Body) { Invoke-Api 'POST' $Path $Body }
function Wait-For([string]$Path, [scriptblock]$Finished) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $body = Get-Api $Path
        if (& $Finished $body) { return $body }
        Start-Sleep -Seconds 3
    }
    Fail "timed out waiting for $Path"
}

Write-Host "E2E against $BaseUrl"
if ((Get-Api '/health').status -eq 'ok') { Pass 'GET /health' } else { Fail 'GET /health' }
if ((Get-Api '/ready').checks.database -eq 'ok') { Pass 'GET /ready (database)' } else { Fail 'GET /ready' }
# Windows PowerShell 5.1 returns a top-level JSON array as one object; piping unrolls it.
$architectures = @(Get-Api '/research/architectures' | ForEach-Object { $_ })
if ($architectures.Count -eq 3) { Pass 'GET /research/architectures lists 3' } else { Fail "expected 3 architectures, got $($architectures.Count)" }

try {
    Post-Api '/research/query' @{ query = '   ' } | Out-Null
    Fail 'blank query was accepted'
} catch {
    if ($_.Exception.Response.StatusCode.value__ -eq 422) { Pass 'blank query rejected (422)' } else { throw }
}

$run = Post-Api '/research/query' @{ query = 'How do heat pumps perform in cold climates?'; architecture = 'react' }
Pass "POST /research/query -> $($run.run_id)"
$status = Wait-For "/research/$($run.run_id)/status" { param($d) $d.status -in 'done', 'failed', 'cancelled' }
if ($status.status -eq 'done') { Pass 'run finished: done' } else { Fail "run ended as $($status.status)" }

$result = Get-Api "/research/$($run.run_id)/result"
if ($result.report.sections.Count -ge 2) { Pass 'result has a report' } else { Fail 'report has too few sections' }
if ($result.citation_stats.invalid -eq 0) { Pass 'no invented citations' } else { Fail 'invented citations' }
$trace = Get-Api "/research/$($run.run_id)/trace"
if ($trace.steps.Count -gt 0) { Pass 'trace has steps' } else { Fail 'trace is empty' }
Write-Host "        jaeger: $($trace.jaeger_url)"

$comparison = Post-Api '/research/compare' @{ query = 'Is nuclear power cheaper than solar over 30 years?' }
Pass "POST /research/compare -> $($comparison.comparison_id)"
$done = Wait-For "/research/compare/$($comparison.comparison_id)" { param($d) $d.status -in 'done', 'failed' }
if ($done.evaluations.Count -eq 3) { Pass 'comparison stored 3 evaluations' } else { Fail 'comparison not evaluated' }
Write-Host "        $($done.summary)"

$metrics = Invoke-WebRequest -Uri "$BaseUrl/metrics" -Headers $headers -UseBasicParsing
if ($metrics.Content -match 'research_queue_depth') { Pass 'GET /metrics (API)' } else { Fail 'GET /metrics' }

$mcpHeaders = $headers.Clone()
$mcpHeaders['Accept'] = 'application/json, text/event-stream'
$mcp = Invoke-RestMethod -Method Post -Uri "$BaseUrl/mcp" -Headers $mcpHeaders -ContentType 'application/json' `
    -Body '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
if ($mcp.result.tools.Count -eq 7) { Pass 'MCP /mcp lists 7 tools' } else { Fail 'MCP tools/list' }

Write-Host 'All end-to-end checks passed.'
