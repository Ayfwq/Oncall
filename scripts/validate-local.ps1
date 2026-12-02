param([switch]$External)
$ErrorActionPreference="Stop"
$root=(Resolve-Path "$PSScriptRoot\..").Path
Set-Location $root

function Invoke-CheckedNative {
  param(
    [Parameter(Mandatory)][string]$FailureMessage,
    [Parameter(Mandatory)][scriptblock]$Command
  )
  & $Command
  $exitCode = $LASTEXITCODE
  if ($exitCode -ne 0) {
    throw "$FailureMessage (exit code $exitCode)."
  }
}

Write-Host "== Docker infrastructure =="
Invoke-CheckedNative -FailureMessage "Docker infrastructure status check failed" -Command { docker compose ps }
Invoke-CheckedNative -FailureMessage "Monitoring infrastructure status check failed" -Command { docker compose -f compose.local.monitoring.yaml ps }
Write-Host "== Python doctor =="
Invoke-CheckedNative -FailureMessage "Python doctor failed" -Command { uv run --no-sync oncall-doctor }
Write-Host "== Python compile =="
Invoke-CheckedNative -FailureMessage "Python compile check failed" -Command { uv run --no-sync python -m compileall -q backend/src backend/tests scripts }
Write-Host "== Offline contract/unit tests =="
& "$root\scripts\test.ps1" -Layer offline
if ($LASTEXITCODE -ne 0) { throw "Offline test layer failed (exit code $LASTEXITCODE)." }
Write-Host "== API/PostgreSQL integration tests =="
& "$root\scripts\test.ps1" -Layer integration
if ($LASTEXITCODE -ne 0) { throw "Integration test layer failed (exit code $LASTEXITCODE)." }
Write-Host "== RAG/Milvus integration tests =="
& "$root\scripts\test.ps1" -Layer rag
if ($LASTEXITCODE -ne 0) { throw "RAG test layer failed (exit code $LASTEXITCODE)." }
Write-Host "== Frontend tests =="
Push-Location frontend
try {
  Invoke-CheckedNative -FailureMessage "Frontend tests failed" -Command { npm test }
  Write-Host "== Frontend production build =="
  Invoke-CheckedNative -FailureMessage "Frontend production build failed" -Command { npm run build }
} finally { Pop-Location }
Invoke-CheckedNative -FailureMessage "Ruff check failed" -Command { uv run --no-sync ruff check backend/src backend/tests scripts }
Invoke-CheckedNative -FailureMessage "Mypy type check failed" -Command { uv run --no-sync mypy backend/src/oncall }
if ($External) {
  Write-Host "== External credentials/API checks =="
  Invoke-CheckedNative -FailureMessage "External API check failed" -Command { uv run --no-sync python scripts/check_external.py --required }
}
Write-Host "LOCAL VALIDATION: PASS"
