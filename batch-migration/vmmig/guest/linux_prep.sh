#!/bin/bash
# VMMIG - Linux guest NVMe PREPARATION (run through az vm run-command).
# NOT VALIDATED FOR PRODUCTION - provided as a help. Validate on a test VM first.
# Derived from 02-upgrade-dsv2-inplace-to-v6.sh (field lessons: pci_hyperv, LVM rd.lvm.vg, fstab).
set -e
DRIVERS="nvme nvme_core pci_hyperv hv_vmbus hv_storvsc hv_netvsc hv_utils"
if command -v dracut >/dev/null 2>&1; then
  echo "add_drivers+=\" $DRIVERS \"" > /etc/dracut.conf.d/nvme.conf
  dracut -f --regenerate-all --add-drivers "$DRIVERS" >/dev/null 2>&1 || dracut -f --regenerate-all >/dev/null 2>&1
elif command -v update-initramfs >/dev/null 2>&1; then
  for m in $DRIVERS; do grep -q "^$m\$" /etc/initramfs-tools/modules || echo "$m" >> /etc/initramfs-tools/modules; done
  update-initramfs -u -k all >/dev/null 2>&1
fi
ROOT_SRC=$(findmnt -no SOURCE / || true)
RDLVM=""
if command -v lvs >/dev/null 2>&1 && lvs "$ROOT_SRC" >/dev/null 2>&1; then
  VG=$(lvs --noheadings -o vg_name "$ROOT_SRC" | tr -d " "); RDLVM="rd.lvm.vg=${VG}"
fi
ARGS="nvme_core.io_timeout=240 ${RDLVM}"
if command -v grubby >/dev/null 2>&1; then
  grubby --update-kernel=ALL --args="$ARGS" || true
elif [ -f /etc/default/grub ]; then
  for a in $ARGS; do grep -q "$a" /etc/default/grub || sed -i "s#\(GRUB_CMDLINE_LINUX=\"\)#\1$a #" /etc/default/grub; done
  if command -v update-grub >/dev/null 2>&1; then update-grub >/dev/null 2>&1
  elif command -v grub2-mkconfig >/dev/null 2>&1; then
    for cfg in /boot/grub2/grub.cfg /boot/efi/EFI/*/grub.cfg; do [ -f "$cfg" ] && grub2-mkconfig -o "$cfg" >/dev/null 2>&1 || true; done
  fi
fi
if command -v lsinitramfs >/dev/null 2>&1; then IMG=$(ls -1v /boot/initrd.img-* 2>/dev/null | grep -v -- -rescue | tail -n1); L=lsinitramfs
else IMG=$(ls -1v /boot/initramfs-*.img 2>/dev/null | grep -v -e kdump -e rescue | tail -n1); L=lsinitrd; fi
N=MISSING; P=MISSING
if [ -n "$IMG" ]; then LIST=$($L "$IMG" 2>/dev/null); echo "$LIST" | grep -q nvme && N=OK; echo "$LIST" | grep -q pci-hyperv && P=OK; fi
KVER=$(basename "$IMG" 2>/dev/null | sed -E 's/^initrd\.img-//; s/^initramfs-//; s/\.img$//')
[ -n "$KVER" ] && [ -d "/lib/modules/$KVER" ] || KVER=$(uname -r)
grep -q "/nvme.ko" "/lib/modules/$KVER/modules.builtin" 2>/dev/null && N=OK
grep -q "pci-hyperv\|pci_hyperv" "/lib/modules/$KVER/modules.builtin" 2>/dev/null && P=OK
LVM_OK=OK
if [ -n "$RDLVM" ]; then
  grep -rqs "rd.lvm.vg" /boot/loader/entries/ /boot/grub2/grub.cfg /boot/grub/grub.cfg /etc/default/grub && LVM_OK=OK || LVM_OK=MISSING
fi
FSTAB_OK=OK; grep -Eq "^[[:space:]]*/dev/sd" /etc/fstab && FSTAB_OK=BAD
READY=NO
[ "$N" = OK ] && [ "$P" = OK ] && [ "$LVM_OK" = OK ] && [ "$FSTAB_OK" = OK ] && READY=YES
echo "VMMIG_JSON={\"img\":\"$IMG\",\"initramfs_nvme\":\"$N\",\"initramfs_pci_hyperv\":\"$P\",\"rdlvm\":\"$RDLVM\",\"lvm_ok\":\"$LVM_OK\",\"fstab_ok\":\"$FSTAB_OK\",\"nvme_ready\":\"$READY\"}"
