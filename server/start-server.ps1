#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Runs the CZN replay server and points the game at it.

.DESCRIPTION
    Redirects both game hosts (Asia and Global) to 127.0.0.1 in the hosts file, then runs
    server/replay_server.py on port 13701. On exit (Ctrl+C) the redirect is removed and the
    game connects to the real servers again.

    The server's TLS certificate is signed by the mitmproxy CA, which must be trusted for the
    current user. start-capture.ps1 sets that up; stop-capture.ps1 removes it.
.PARAMETER QuickBattles
    Chaos enemies start at 1 HP (later ones at 1% stats), so one hit ends each fight. The run's
    HP still changes as in the recorded battle.
#>
param([switch]$QuickBattles)
$ErrorActionPreference = 'Stop'
$Root      = Split-Path -Parent $PSScriptRoot
$Python    = Join-Path $Root '.venv\Scripts\python.exe'
$Server    = Join-Path $PSScriptRoot 'replay_server.py'
$HostsFile = Join-Path $env:SystemRoot 'System32\drivers\etc\hosts'
$Marker    = '# CZN-PS'
$GameHosts = @(
    'live-czn-gamelksj2nmf.game.playstove.com',
    'live-g-czn-gamemjc2n1x.game.playstove.com'
)

. (Join-Path $Root 'capture\hosts-lib.ps1')

if (-not (Test-Path $Python)) { throw "Python venv not found at $Python." }
if (Test-HostsBlock $HostsFile $Marker) {
    throw "A CZN-PS hosts block already exists (capture still running?). Run capture\stop-capture.ps1 first."
}
$caCert = Join-Path $env:USERPROFILE '.mitmproxy\mitmproxy-ca-cert.cer'
if (-not (Test-Path $caCert)) { throw "mitmproxy CA not found. Run capture\start-capture.ps1 once first." }
$thumb = (New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 $caCert).Thumbprint
if (-not (Test-Path "Cert:\CurrentUser\Root\$thumb")) {
    Write-Host "Trusting the mitmproxy CA for the current user. Accept the Windows security prompt."
    certutil -user -addstore -f Root $caCert | Out-Null
}

Add-HostsBlock $HostsFile $Marker ($GameHosts | ForEach-Object { "127.0.0.1 $_" })
ipconfig /flushdns | Out-Null
Write-Host "Game hosts now point at this PC. Start the game from STOVE. Ctrl+C here to stop."
Write-Host ""
try {
    $serverArgs = @()
    if ($QuickBattles) { $serverArgs += '--quick-battles' }
    & $Python -I $Server @serverArgs
}
finally {
    Remove-HostsBlock $HostsFile $Marker
    ipconfig /flushdns | Out-Null
    Write-Host "Hosts redirect removed. The game connects to the real servers again."
}
