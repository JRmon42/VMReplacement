# VMMIG - Windows guest PREPARATION phase A (run through az vm run-command).
# NOT VALIDATED FOR PRODUCTION - provided as a help. Validate on a test VM first.
# Placeholders replaced by the toolkit: __SET_STORNVME__ __MOVE_PAGEFILE__ __DISABLE_HIBERNATE__
$ErrorActionPreference = 'Stop'
$r = [ordered]@{ ok = $true; actions = @(); errors = @(); reboot_required = $false }
try {
  if (__SET_STORNVME__) {
    $k = 'HKLM:\SYSTEM\CurrentControlSet\Services\stornvme'
    if (-not (Test-Path $k)) { throw 'stornvme service key not found - this Windows version cannot boot on NVMe' }
    $before = (Get-ItemProperty $k).Start
    Set-ItemProperty $k -Name Start -Value 0 -Type DWord
    $sub = "$k\StartOverride"
    if (Test-Path $sub) { Remove-Item $sub -Recurse -Force; $r.actions += 'removed stornvme\StartOverride' }
    $r.actions += "stornvme Start $before -> 0"
  }
  if (__MOVE_PAGEFILE__) {
    $cs = Get-CimInstance Win32_ComputerSystem
    $pfs = @(Get-CimInstance Win32_PageFileSetting)
    $onD = $pfs | Where-Object { $_.Name -like 'D:*' }
    if ($cs.AutomaticManagedPagefile -or $onD) {
      if ($cs.AutomaticManagedPagefile) { Set-CimInstance -InputObject $cs -Property @{ AutomaticManagedPagefile = $false } }
      foreach ($p in $onD) { Remove-CimInstance -InputObject $p }
      if (-not (Get-CimInstance Win32_PageFileSetting | Where-Object { $_.Name -like 'C:*' })) {
        New-CimInstance -ClassName Win32_PageFileSetting -Property @{ Name = 'C:\pagefile.sys'; InitialSize = [uint32]0; MaximumSize = [uint32]0 } | Out-Null
      }
      $r.actions += 'page file moved to C:\pagefile.sys (system managed)'
      $r.reboot_required = $true
    } else { $r.actions += 'page file already off D:' }
  }
  if (__DISABLE_HIBERNATE__) {
    if (Test-Path 'C:\hiberfil.sys') { powercfg /h off | Out-Null; $r.actions += 'hibernation disabled (hiberfil.sys blocks the MBR2GPT shrink)'; $r.reboot_required = $true }
  }
} catch { $r.ok = $false; $r.errors += "$_" }
"VMMIG_JSON=" + ($r | ConvertTo-Json -Compress -Depth 4)
