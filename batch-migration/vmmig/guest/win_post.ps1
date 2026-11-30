# VMMIG - READ-ONLY Windows post-migration check. NOT VALIDATED FOR PRODUCTION.
$ErrorActionPreference = 'SilentlyContinue'
$r = [ordered]@{ ok = $true; errors = @() }
$r.disks = @(Get-Disk | ForEach-Object { "{0}:{1}:{2}:{3}GB:{4}" -f $_.Number, $_.BusType, $_.OperationalStatus, [math]::Round($_.Size / 1GB), $_.PartitionStyle })
$off = @(Get-Disk | Where-Object { $_.OperationalStatus -ne 'Online' -and $_.PartitionStyle -ne 'RAW' })
$r.offline_disks = $off.Count
$r.raw_disks = @(Get-Disk | Where-Object { $_.PartitionStyle -eq 'RAW' } | ForEach-Object { "{0}:{1}GB" -f $_.Number, [math]::Round($_.Size / 1GB) })
$r.volumes = @(Get-Volume | Where-Object DriveLetter | ForEach-Object { "{0}:{1}GB free" -f $_.DriveLetter, [math]::Round($_.SizeRemaining / 1GB) })
$r.secure_boot = try { Confirm-SecureBootUEFI } catch { 'n/a (BIOS or unsupported)' }
$r.pagefiles = @(Get-CimInstance Win32_PageFileUsage | ForEach-Object { $_.Name })
$r.auto_services_stopped = @(Get-CimInstance Win32_Service -Filter "StartMode='Auto' AND State<>'Running'" | Select-Object -First 15 | ForEach-Object { $_.Name })
if ($r.offline_disks -gt 0) { $r.ok = $false; $r.errors += "$($r.offline_disks) data disk(s) offline - run 'Set-Disk -Number N -IsOffline `$false' after checking (SAN policy)" }
"VMMIG_JSON=" + ($r | ConvertTo-Json -Compress -Depth 3)
