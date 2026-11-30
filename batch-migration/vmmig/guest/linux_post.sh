#!/bin/bash
# VMMIG - READ-ONLY Linux post-migration check. NOT VALIDATED FOR PRODUCTION.
MISSING=""
while read -r src tgt typ opts rest; do
  case "$src" in ''|\#*) continue;; esac
  [ "$typ" = swap ] && continue
  echo "$opts" | grep -qw noauto && continue
  findmnt -n "$tgt" >/dev/null 2>&1 || MISSING="$MISSING $tgt"
done < /etc/fstab
STATE=$(systemctl is-system-running 2>/dev/null)
FAILED=$(systemctl --failed --no-legend 2>/dev/null | awk '{print $1}' | head -n 10 | tr '\n' ' ')
NVME=$(ls /dev/nvme*n1 2>/dev/null | tr '\n' ' ')
UEFI=$([ -d /sys/firmware/efi ] && echo yes || echo no)
SB=$(mokutil --sb-state 2>/dev/null | head -n1)
OK=yes; [ -n "$MISSING" ] && OK=no
echo "VMMIG_JSON={\"ok\":\"$OK\",\"fstab_not_mounted\":\"$MISSING\",\"system_state\":\"$STATE\",\"failed_units\":\"$FAILED\",\"nvme_devices\":\"$NVME\",\"uefi\":\"$UEFI\",\"secure_boot\":\"$SB\",\"kernel\":\"$(uname -r)\"}"
