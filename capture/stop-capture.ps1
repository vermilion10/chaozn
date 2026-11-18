#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Undoes everything start-capture.ps1 set up: the hosts redirect and the trusted mitmproxy CA.
    Safe to run more than once.
#>
$ErrorActionPreference = 'Stop'
$HostsFile = Join-Path $env:SystemRoot 'System32\drivers\etc\hosts'
$Marker    = '# CZN-PS'
. (Join-Path $PSScriptRoot 'hosts-lib.ps1')

if (Test-HostsBlock $HostsFile $Marker) {
    Remove-HostsBlock $HostsFile $Marker
    ipconfig /flushdns | Out-Null
    Write-Host "Removed the CZN-PS hosts block."
} else {
    Write-Host "No CZN-PS hosts block found."
}

$caCert = Join-Path $env:USERPROFILE '.mitmproxy\mitmproxy-ca-cert.cer'
if (Test-Path $caCert) {
    $thumb = (New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 $caCert).Thumbprint
    if (Test-Path "Cert:\CurrentUser\Root\$thumb") {
        Write-Host "Removing the mitmproxy CA from the user Root store. Accept the Windows prompt."
        certutil -user -delstore Root $thumb | Out-Null
    }
    Write-Host ("mitmproxy CA trusted: " + [bool](Test-Path "Cert:\CurrentUser\Root\$thumb"))
} else {
    Write-Host "No mitmproxy CA file found."
}
