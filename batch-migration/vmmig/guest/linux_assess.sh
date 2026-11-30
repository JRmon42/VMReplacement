#!/bin/bash
# VMMIG - READ-ONLY Linux guest assessment (run through az vm run-command).
# NOT VALIDATED FOR PRODUCTION - provided as a help. It changes nothing in the guest.
j() { printf '"%s":"%s",' "$1" "$(printf '%s' "$2" | tr -d '"\\' | tr '\n' ' ' | cut -c1-400)"; }
. /etc/os-release 2>/dev/null
OUT="{"
OUT+=$(j distro_id "$ID"); OUT+=$(j distro_like "$ID_LIKE"); OUT+=$(j version_id "$VERSION_ID"); OUT+=$(j pretty "$PRETTY_NAME")
OUT+=$(j kernel "$(uname -r)")
ROOTDEV=$(findmnt -no SOURCE / 2>/dev/null)
BOOTSRC=$(df /boot 2>/dev/null | awk 'NR==2{print $1}')
BOOTDISK="/dev/$(lsblk -no pkname "$BOOTSRC" 2>/dev/null | head -n1)"
OUT+=$(j root_source "$ROOTDEV"); OUT+=$(j boot_disk "$BOOTDISK")
OUT+=$(j pttype "$(blkid "$BOOTDISK" -o value -s PTTYPE 2>/dev/null)")
OUT+=$(j efi_partition "$(fdisk -l "$BOOTDISK" 2>/dev/null | grep -i EFI | awk '{print $1}' | head -n1)")
grep -qs '/boot/efi' /etc/fstab && OUT+=$(j efi_in_fstab yes) || OUT+=$(j efi_in_fstab no)
[ -d /sys/firmware/efi ] && OUT+=$(j booted_uefi yes) || OUT+=$(j booted_uefi no)
OUT+=$(j fstab_sdx "$(grep -Ec '^[[:space:]]*/dev/sd' /etc/fstab 2>/dev/null)")
OUT+=$(j fstab_sdx_lines "$(grep -E '^[[:space:]]*/dev/sd' /etc/fstab 2>/dev/null)")
LVM=no; VG=""
if command -v lvs >/dev/null 2>&1 && lvs "$ROOTDEV" >/dev/null 2>&1; then LVM=yes; VG=$(lvs --noheadings -o vg_name "$ROOTDEV" | tr -d ' '); fi
OUT+=$(j root_lvm "$LVM"); OUT+=$(j root_vg "$VG")
if command -v dracut >/dev/null 2>&1; then TOOL=dracut; elif command -v update-initramfs >/dev/null 2>&1; then TOOL=update-initramfs; elif command -v mkinitrd >/dev/null 2>&1; then TOOL=mkinitrd; else TOOL=none; fi
OUT+=$(j initramfs_tool "$TOOL")
if command -v lsinitramfs >/dev/null 2>&1; then IMG=$(ls -1v /boot/initrd.img-* 2>/dev/null | grep -v -- -rescue | tail -n1); L=lsinitramfs
else IMG=$(ls -1v /boot/initramfs-*.img 2>/dev/null | grep -v -e kdump -e rescue | tail -n1); L=lsinitrd; fi
OUT+=$(j newest_initramfs "$IMG")
N=MISSING; P=MISSING
if [ -n "$IMG" ] && command -v $L >/dev/null 2>&1; then
  LIST=$($L "$IMG" 2>/dev/null)
  echo "$LIST" | grep -q nvme && N=OK
  echo "$LIST" | grep -q pci-hyperv && P=OK
fi
KVER=$(basename "$IMG" 2>/dev/null | sed -E 's/^initrd\.img-//; s/^initramfs-//; s/\.img$//')
[ -n "$KVER" ] && [ -d "/lib/modules/$KVER" ] || KVER=$(uname -r)
OUT+=$(j boot_kernel "$KVER")
modinfo -k "$KVER" nvme 2>/dev/null | grep -qi builtin && N=OK
modinfo -k "$KVER" pci_hyperv 2>/dev/null | grep -qi builtin && P=OK
grep -q "pci_hyperv\|pci-hyperv" "/lib/modules/$KVER/modules.builtin" 2>/dev/null && P=OK
grep -q "/nvme.ko" "/lib/modules/$KVER/modules.builtin" 2>/dev/null && N=OK
OUT+=$(j initramfs_nvme "$N"); OUT+=$(j initramfs_pci_hyperv "$P")
grep -q nvme_core.io_timeout /proc/cmdline && OUT+=$(j io_timeout yes) || OUT+=$(j io_timeout no)
OUT+=$(j secureboot_state "$(mokutil --sb-state 2>/dev/null | head -n1)")
OUT+=$(j tainted "$(cat /proc/sys/kernel/tainted 2>/dev/null)")
OUT+=$(j unsigned_modules "$(for m in $(lsmod | awk 'NR>1{print $1}'); do s=$(modinfo -F signer $m 2>/dev/null); [ -z "$s" ] && modinfo -F filename $m 2>/dev/null | grep -qv builtin && echo -n "$m "; done)")
OUT+=$(j dkms "$(command -v dkms >/dev/null && dkms status 2>/dev/null | tr '\n' ';')")
OUT+=$(j resource_disk_mount "$(findmnt -no TARGET /dev/disk/azure/resource-part1 2>/dev/null)")
RD=$(findmnt -no TARGET /dev/disk/azure/resource-part1 2>/dev/null)
[ -n "$RD" ] && OUT+=$(j resource_disk_items "$(ls -A "$RD" 2>/dev/null | grep -v -e lost+found -e DATALOSS_WARNING_README.txt -e swapfile | head -n 15 | tr '\n' ' ')")
OUT+=$(j waagent_swap "$(grep -E '^ResourceDisk.EnableSwap' /etc/waagent.conf 2>/dev/null)")
OUT+=$(j swap "$(swapon --show=NAME --noheadings 2>/dev/null | tr '\n' ' ')")
OUT+=$(j cloud_init "$(command -v cloud-init >/dev/null && echo yes || echo no)")
OUT+=$(j azure_udev "$( [ -e /dev/disk/azure ] && echo yes || echo no)")
OUT+=$(j free_root "$(df -h / | awk 'NR==2{print $4}')")
OUT+=$(j free_boot "$(df -h /boot | awk 'NR==2{print $4}')")
OUT+="\"ok\":\"yes\"}"
echo "VMMIG_JSON=$OUT"
