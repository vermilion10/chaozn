# Helpers for adding and removing a marked block in the Windows hosts file.

function Test-HostsBlock([string]$Path, [string]$Marker) {
    return [bool](Select-String -Path $Path -SimpleMatch "$Marker START" -Quiet)
}

function Add-HostsBlock([string]$Path, [string]$Marker, [string[]]$Lines) {
    $block = @('', "$Marker START") + $Lines + @("$Marker END")
    Add-Content -Path $Path -Value $block -Encoding ASCII
}

function Remove-HostsBlock([string]$Path, [string]$Marker) {
    $kept = New-Object System.Collections.Generic.List[string]
    $inside = $false
    foreach ($line in [System.IO.File]::ReadAllLines($Path)) {
        if ($line -eq "$Marker START") { $inside = $true; continue }
        if ($line -eq "$Marker END")   { $inside = $false; continue }
        if (-not $inside) { $kept.Add($line) }
    }
    while ($kept.Count -gt 0 -and $kept[$kept.Count - 1].Trim() -eq '') { $kept.RemoveAt($kept.Count - 1) }
    [System.IO.File]::WriteAllLines($Path, $kept, [System.Text.Encoding]::ASCII)
}
