# VMMIG - Windows guest PREPARATION phase B: MBR -> GPT conversion (run through az vm run-command).
# NOT VALIDATED FOR PRODUCTION - provided as a help. Validate on a test VM first.
# WARNING: after a successful conversion the VM can ONLY boot in UEFI (Gen2) mode.
# The toolkit deallocates the VM and enables Trusted Launch immediately afterwards.
# Placeholder: __REQUIRE_PAGEFILE_OFF_D__
$ErrorActionPreference = 'Continue'
$r = [ordered]@{ ok = $false; converted = $false; errors = @() }
$disk = Get-Disk | Where-Object { $_.IsBoot -or $_.IsSystem } | Select-Object -First 1
$r.partition_style_before = "$($disk.PartitionStyle)"
if ($r.partition_style_before -eq 'GPT') { $r.ok = $true; $r.note = 'already GPT'; "VMMIG_JSON=" + ($r | ConvertTo-Json -Compress); exit 0 }
if (__REQUIRE_PAGEFILE_OFF_D__) {
  $pf = @(Get-CimInstance Win32_PageFileUsage | ForEach-Object { $_.Name })
  if ($pf | Where-Object { $_ -like 'D:*' }) { $r.errors += "page file still on D: ($($pf -join ',')) - reboot after phase A did not happen"; "VMMIG_JSON=" + ($r | ConvertTo-Json -Compress); exit 1 }
}
$log = Join-Path $env:TEMP 'vmmig-mbr2gpt'
New-Item -ItemType Directory -Force $log | Out-Null
$v = & "$env:windir\System32\MBR2GPT.exe" /validate /disk:$($disk.Number) /allowFullOS /logs:$log 2>&1
$r.validate_exit = $LASTEXITCODE
$r.validate_output = (@($v) | Select-Object -Last 6) -join ' | '
if ($LASTEXITCODE -ne 0) {
  $sa = Get-ChildItem $log -Filter setupact.log -Recurse | Select-Object -First 1
  if ($sa) { $r.log_tail = (Get-Content $sa.FullName -Tail 10) -join ' | ' }
  $r.errors += 'MBR2GPT /validate failed - nothing was converted'
  "VMMIG_JSON=" + ($r | ConvertTo-Json -Compress -Depth 3); exit 1
}
$c = & "$env:windir\System32\MBR2GPT.exe" /convert /disk:$($disk.Number) /allowFullOS /logs:$log 2>&1
$r.convert_exit = $LASTEXITCODE
$r.convert_output = (@($c) | Select-Object -Last 8) -join ' | '
$after = (Get-Disk -Number $disk.Number).PartitionStyle
$r.partition_style_after = "$after"
$r.converted = ($LASTEXITCODE -eq 0 -and "$after" -eq 'GPT')
$r.ok = $r.converted
if (-not $r.ok) { $r.errors += 'MBR2GPT /convert failed' }
if ($r.converted) {
  # MBR2GPT keeps the old 'System Reserved' partition as a GPT basic-data partition: Windows would mount it as D:
  # at the next boot (taking the letter of the temp/data disk). Hide it (no default drive letter).
  try {
    Update-Disk -Number $disk.Number
    $osPartNum = (Get-Partition -DriveLetter C).PartitionNumber
    $hidden = @()
    foreach ($p in @(Get-Partition -DiskNumber $disk.Number)) {
      if ($p.PartitionNumber -eq $osPartNum) { continue }
      if ($p.GptType -ne '{ebd0a0a2-b9e5-4433-87c0-68b6b72699c7}' -or $p.Size -gt 1.5GB) { continue }
      Set-Partition -DiskNumber $disk.Number -PartitionNumber $p.PartitionNumber -NoDefaultDriveLetter $true -ErrorAction Stop
      if ($p.DriveLetter -and [int][char]$p.DriveLetter -ne 0) {
        Remove-PartitionAccessPath -DiskNumber $disk.Number -PartitionNumber $p.PartitionNumber -AccessPath "$($p.DriveLetter):\" -ErrorAction SilentlyContinue
      }
      $hidden += "$($p.PartitionNumber):$([math]::Round($p.Size / 1MB))MB"
    }
    $r.old_system_partition_hidden = $hidden
  } catch { $r.warnings = @("could not hide the old System Reserved partition: $_") }
}
"VMMIG_JSON=" + ($r | ConvertTo-Json -Compress -Depth 3)
