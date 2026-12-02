param(
  [ValidateSet('mock','configured')]
  [string]$Model = 'mock',
  [string[]]$CaseId = @(),
  [ValidateRange(1,8)]
  [int]$Concurrency = 1,
  [Parameter(Mandatory)]
  [string]$Out
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path "$PSScriptRoot\..").Path
$destination = [IO.Path]::GetFullPath($Out, (Get-Location).Path)
if (Test-Path -LiteralPath $destination) { throw "Output already exists: $destination" }
$venv = Join-Path $root '.venv\Scripts'
$python = Join-Path $venv 'python.exe'
$alembic = Join-Path $venv 'alembic.exe'
if (!(Test-Path -LiteralPath $python) -or !(Test-Path -LiteralPath $alembic)) {
  throw 'Install the repository dependencies before running the benchmark.'
}
$name = 'oncall-eval-' + [guid]::NewGuid().ToString('N').Substring(0, 12)
$tmp = Join-Path ([IO.Path]::GetTempPath()) $name
New-Item -ItemType Directory -Path $tmp | Out-Null
$ini = Join-Path $tmp 'alembic.ini'
$previousUrl = $env:ONCALL_EVAL_DATABASE_URL
$started = $false

try {
  docker run -d --rm --name $name -e POSTGRES_USER=oncall -e POSTGRES_PASSWORD=oncall -e POSTGRES_DB=oncall -p 127.0.0.1::5432 postgres:16-alpine | Out-Null
  if ($LASTEXITCODE -ne 0) { throw 'Could not start the evaluation database.' }
  $started = $true
  $port = ((docker port $name 5432/tcp) -split ':')[-1]
  if ($LASTEXITCODE -ne 0 -or $port -notmatch '^\d+$') { throw 'Could not read the evaluation database port.' }
  $live = $false
  for ($i = 0; $i -lt 30; $i++) {
    docker exec $name pg_isready -U oncall -d oncall *> $null
    if ($LASTEXITCODE -eq 0) { $live = $true; break }
    Start-Sleep -Seconds 1
  }
  if (!$live) { throw 'Evaluation database did not become ready.' }
  $env:ONCALL_EVAL_DATABASE_URL = "postgresql+asyncpg://oncall:oncall@127.0.0.1:$port/oncall"
  $envFile = Join-Path $tmp '.env'
  Set-Content -LiteralPath $envFile -Value "ONCALL_DATABASE_URL=$env:ONCALL_EVAL_DATABASE_URL"
  $migrations = Join-Path $root 'backend\alembic'
  $sourceIni = Get-Content -LiteralPath (Join-Path $root 'backend\alembic.ini') -Raw
  Set-Content -LiteralPath $ini -Value $sourceIni.Replace('script_location = backend/alembic', "script_location = $migrations")

  Push-Location $tmp
  try {
    & $alembic -c $ini upgrade head
    if ($LASTEXITCODE -ne 0) { throw 'Evaluation migration failed.' }
  } finally { Pop-Location }

  $replayArgs = @('--model', $Model, '--out', $destination, '--concurrency', $Concurrency)
  foreach ($id in $CaseId) { $replayArgs += @('--case', $id) }
  & $python (Join-Path $root 'evaluation\incident_v1\run_agent.py') @replayArgs
  if ($LASTEXITCODE -ne 0) { throw "A replay failed. Check the export at $destination." }
} finally {
  $env:ONCALL_EVAL_DATABASE_URL = $previousUrl
  if ($started) { docker stop $name | Out-Null }
}
