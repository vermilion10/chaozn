#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Redirects the Chaos Zero Nightmare game server to a local mitmproxy and records all traffic.

.DESCRIPTION
    1. Resolves the real game server IP (DNS only, ignoring the hosts file).
    2. Creates the mitmproxy CA if needed and trusts it for the current user.
    3. Points the game host at 127.0.0.1 in the hosts file (between CZN-PS markers).
    4. Runs mitmdump in reverse mode on 127.0.0.1:13701, forwarding to the real server.
    On exit (Ctrl+C), the hosts entry is removed. Run stop-capture.ps1 to also remove the CA.

.EXAMPLE
    .\start-capture.ps1               # Global server
    .\start-capture.ps1 -Region asia  # Asia server
#>
param(
    [ValidateSet('global', 'asia')]
    [string]$Region = 'global'
)

$ErrorActionPreference = 'Stop'
$Root      = Split-Path -Parent $PSScriptRoot
$Mitmdump  = Join-Path $Root '.venv\Scripts\mitmdump.exe'
$Python    = Join-Path $Root '.venv\Scripts\python.exe'
$Addon     = Join-Path $PSScriptRoot 'czn_logger.py'
$HostsFile = Join-Path $env:SystemRoot 'System32\drivers\etc\hosts'
$Port      = 13701
$Marker    = '# CZN-PS'
$GameHosts = @{
    global = 'live-g-czn-gamemjc2n1x.game.playstove.com'
    asia   = 'live-czn-gamelksj2nmf.game.playstove.com'
}
$GameHost  = $GameHosts[$Region]

. (Join-Path $PSScriptRoot 'hosts-lib.ps1')

if (-not (Test-Path $Mitmdump)) { throw "mitmdump not found at $Mitmdump. Create the .venv first (see README)." }
if (Test-HostsBlock $HostsFile $Marker) {
    throw "A CZN-PS hosts block already exists. Run stop-capture.ps1 first."
}

# 1. Real server IP, straight from DNS so a stale hosts entry cannot fool us.
$ip = (Resolve-DnsName -Name $GameHost -Type A -DnsOnly |
       Where-Object { $_.IP4Address } | Select-Object -First 1).IP4Address
if (-not $ip -or $ip -like '127.*') { throw "Could not resolve $GameHost to a real address (got '$ip')." }
Write-Host "Game server $GameHost -> $ip"

# 2. mitmproxy CA, trusted for this user only.
$caDir  = Join-Path $env:USERPROFILE '.mitmproxy'
$caCert = Join-Path $caDir 'mitmproxy-ca-cert.cer'
if (-not (Test-Path $caCert)) {
    & $Python -I -c "from pathlib import Path; from mitmproxy.certs import CertStore; CertStore.from_store(Path(r'$caDir'), 'mitmproxy', 2048)"
}
$thumb = (New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 $caCert).Thumbprint
if (-not (Test-Path "Cert:\CurrentUser\Root\$thumb")) {
    Write-Host "Trusting the mitmproxy CA for the current user. Accept the Windows security prompt."
    certutil -user -addstore -f Root $caCert | Out-Null
    if (-not (Test-Path "Cert:\CurrentUser\Root\$thumb")) { throw "The CA was not added to the user Root store." }
}

# 3 + 4. Redirect, run, and always undo the redirect.
$session = Join-Path $Root ("captures\" + (Get-Date -Format 'yyyyMMdd-HHmmss') + "-$Region")
New-Item -ItemType Directory -Force $session | Out-Null
$env:CZN_OUT = $session

Add-HostsBlock $HostsFile $Marker @("127.0.0.1 $GameHost")
ipconfig /flushdns | Out-Null
Write-Host ""
Write-Host "Capture running. Start the game from STOVE now. Press Ctrl+C here to stop."
Write-Host "Writing to $session"
Write-Host ""
try {
    & $Mitmdump `
        --mode "reverse:https://${ip}:${Port}/" `
        --listen-host 127.0.0.1 --listen-port $Port `
        --ssl-insecure `
        --set upstream_cert=false `
        --set keep_host_header=true `
        --set connection_strategy=lazy `
        --set flow_detail=0 `
        -s $Addon
}
finally {
    Remove-HostsBlock $HostsFile $Marker
    ipconfig /flushdns | Out-Null
    Write-Host "Hosts redirect removed. The game connects normally again."
    Write-Host "The mitmproxy CA is still trusted; run stop-capture.ps1 to remove it."
}
