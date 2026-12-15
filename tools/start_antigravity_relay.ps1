<#
.SYNOPSIS
  Starts the local Windows PC TetraLED -> Antigravity CreateConversation Relay.
.EXAMPLE
  $env:TETRALED_RELAY_SECRET = "my-shared-secret"
  .\tools\start_antigravity_relay.ps1
#>
param(
  [int]$Port = 8765,
  [string]$Secret = $env:TETRALED_RELAY_SECRET
)

if ($Secret) {
  $env:TETRALED_RELAY_SECRET = $Secret
}
$env:TETRALED_RELAY_PORT = "$Port"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$relayPy = Join-Path $scriptDir "antigravity_relay.py"

Write-Host "Starting TetraLED Antigravity CreateConversation Relay on port $Port..." -ForegroundColor Cyan
if (-not $env:ANTIGRAVITY_LS_ADDRESS -or -not $env:ANTIGRAVITY_CSRF_TOKEN) {
  Write-Host "Tip: Launch this from an Antigravity terminal (where ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN are already set) so CreateConversation works automatically." -ForegroundColor Yellow
}
python $relayPy
