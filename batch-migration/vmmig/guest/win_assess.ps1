# VMMIG - READ-ONLY Windows guest assessment (run through az vm run-command).
# NOT VALIDATED FOR PRODUCTION - provided as a help. It changes nothing in the guest.
$ErrorActionPreference = 'SilentlyContinue'
$r = [ordered]@{ ok = $true; errors = @() }
try {
  $os = Get-CimInstance Win32_OperatingSystem
  $r.caption = $os.Caption; $r.version = $os.Version; $r.build = [int]$os.BuildNumber
  $r.is_server = ($os.ProductType -ne 1)
  $r.windows_dir = $os.WindowsDirectory
  $bootDisk = Get-Disk | Where-Object { $_.IsBoot -or $_.IsSystem } | Select-Object -First 1
  if (-not $bootDisk) { $bootDisk = Get-Disk -Number 0 }
  $r.boot_disk_number = $bootDisk.Number
  $r.partition_style = "$($bootDisk.PartitionStyle)"
  $parts = @(Get-Partition -DiskNumber $bootDisk.Number)
  $r.partition_count = $parts.Count
  $r.partitions = @($parts | ForEach-Object { $dl = if ($_.DriveLetter -and [int][char]$_.DriveLetter -ne 0) { $_.DriveLetter } else { '-' }; "{0}:{1}:{2}GB" -f $_.PartitionNumber, $dl, [math]::Round($_.Size / 1GB, 1) })
  $r.has_efi_partition = [bool]($parts | Where-Object { $_.GptType -eq '{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}' })
  $c = Get-Volume -DriveLetter C
  $r.c_size_gb = [math]::Round($c.Size / 1GB, 1); $r.c_free_gb = [math]::Round($c.SizeRemaining / 1GB, 1)
  $osPart = Get-Partition -DriveLetter C
  $r.c_is_last_partition = ($osPart.PartitionNumber -eq ($parts | Measure-Object PartitionNumber -Maximum).Maximum)
  # BitLocker (any volume encryption on C: blocks MBR2GPT / Trusted Launch upgrade)
  $bl = Get-BitLockerVolume -MountPoint 'C:' 2>$null
  if ($bl) { $r.bitlocker_c = "$($bl.ProtectionStatus)/$($bl.VolumeStatus)" }
  else {
    $mb = (manage-bde -status C: 2>$null) -join ' '
    $r.bitlocker_c = if ($mb -match 'Protection On') { 'On' } elseif ($mb -match 'Fully Decrypted') { 'Off/FullyDecrypted' } else { 'Unknown' }
  }
  $r.bitlocker_on = ($r.bitlocker_c -match '^On' -or $r.bitlocker_c -match 'Encrypt')
  # NVMe driver start type must be 0 (boot) before switching the controller to NVMe
  $r.stornvme_start = (Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\stornvme').Start
  $r.stornvme_present = Test-Path "$env:windir\System32\drivers\stornvme.sys"
  # Page file / temp disk usage
  $cs = Get-CimInstance Win32_ComputerSystem
  $r.pagefile_auto = [bool]$cs.AutomaticManagedPagefile
  $r.pagefiles = @(Get-CimInstance Win32_PageFileUsage | ForEach-Object { $_.Name })
  $r.pagefile_on_temp = [bool]($r.pagefiles | Where-Object { $_ -like 'D:*' })
  $d = Get-Volume -DriveLetter D
  if ($d) {
    $r.d_label = $d.FileSystemLabel; $r.d_size_gb = [math]::Round($d.Size / 1GB, 1)
    $dPart = Get-Partition -DriveLetter D
    $r.d_on_boot_disk = ($dPart -and $dPart.DiskNumber -eq $bootDisk.Number)
    $files = @(Get-ChildItem D:\ -Force | Where-Object { $_.Name -notin @('pagefile.sys', 'DATALOSS_WARNING_README.txt', 'System Volume Information', '$RECYCLE.BIN', 'CollectGuestLogsTemp', 'swapfile.sys') })
    if (-not $r.d_on_boot_disk) { $r.d_user_items = @($files | Select-Object -First 15 | ForEach-Object { $_.Name }) }
  }
  $r.hiberfil = Test-Path 'C:\hiberfil.sys'
  $r.shadow_copies = @(Get-CimInstance Win32_ShadowCopy).Count
  # MBR2GPT read-only validation (only meaningful on MBR)
  $r.mbr2gpt_present = Test-Path "$env:windir\System32\MBR2GPT.exe"
  if ($r.partition_style -eq 'MBR' -and $r.mbr2gpt_present) {
    $log = Join-Path $env:TEMP 'vmmig-mbr2gpt'
    New-Item -ItemType Directory -Force $log | Out-Null
    $out = & "$env:windir\System32\MBR2GPT.exe" /validate /disk:$($bootDisk.Number) /allowFullOS /logs:$log 2>&1
    $r.mbr2gpt_validate_exit = $LASTEXITCODE
    $r.mbr2gpt_validate_ok = ($LASTEXITCODE -eq 0)
    $r.mbr2gpt_output = (@($out) | Select-Object -Last 6) -join ' | '
    $setact = Get-ChildItem $log -Filter 'setupact.log' -Recurse | Select-Object -First 1
    if ($setact) { $r.mbr2gpt_log_tail = (Get-Content $setact.FullName -Tail 8) -join ' | ' }
  }
  $r.secureboot_capable_os = ($r.build -ge 14393)
  $r.uptime_hours = [math]::Round(((Get-Date) - $os.LastBootUpTime).TotalHours, 1)
  $r.pending_reboot = (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending') -or (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired')
  $r.services_auto_stopped = @(Get-CimInstance Win32_Service -Filter "StartMode='Auto' AND State<>'Running'" | Select-Object -First 10 | ForEach-Object { $_.Name })
} catch { $r.ok = $false; $r.errors += "$_" }
"VMMIG_JSON=" + ($r | ConvertTo-Json -Compress -Depth 4)
