param(
  [ValidateRange(10, 1800)][int]$Timeout=120,
  [switch]$AllowFeishuNotifications
)
$ErrorActionPreference="Stop"
$root=(Resolve-Path "$PSScriptRoot\..").Path
Set-Location $root
if ($AllowFeishuNotifications) {
  uv run python scripts/e2e_smoke.py --timeout $Timeout --allow-feishu-notifications
} else {
  uv run python scripts/e2e_smoke.py --timeout $Timeout
}
if ($LASTEXITCODE -ne 0) {
  throw "Local end-to-end smoke test failed with exit code $LASTEXITCODE."
}
