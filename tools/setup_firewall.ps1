# One-time setup (run as administrator): lets the buoy Brain reach laptop_server.py.
# The Windows Firewall stays ON. These two rules only allow:
#   - this one python.exe (no other program can use them)
#   - on port 5005 (TCP for the data, UDP for the "where is the laptop?" broadcast)
#   - from devices on the same local network (the phone hotspot), never from the internet
# Re-run this script if Python is reinstalled/upgraded (the python.exe path changes).

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Start-Process powershell -Verb RunAs -ArgumentList "-ExecutionPolicy Bypass -File `"$PSCommandPath`""
    exit
}

$python = (& python -c "import sys; print(sys.executable)").Trim()
if (-not (Test-Path $python)) { Write-Error "python.exe not found"; Read-Host "Press Enter"; exit 1 }

Remove-NetFirewallRule -DisplayName "Nemo buoy*" -ErrorAction SilentlyContinue

foreach ($proto in "TCP", "UDP") {
    New-NetFirewallRule -DisplayName "Nemo buoy $proto" -Direction Inbound -Action Allow `
        -Protocol $proto -LocalPort 5005 -Program $python -RemoteAddress LocalSubnet | Out-Null
}

Get-NetFirewallRule -DisplayName "Nemo buoy*" | Format-Table DisplayName, Enabled, Action -AutoSize
Write-Host "Allowed program: $python"
Write-Host "Allowed from:    LocalSubnet only, port 5005"
Read-Host "Done. Press Enter to close"
