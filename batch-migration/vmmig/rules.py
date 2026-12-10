"""Pure decision rules: from collected facts + chosen target -> verdict, reasons, alternative, step plan.

No Azure call here, so every rule is unit-tested offline (tests/test_vmmig.py).
Sources: Microsoft Learn 'Upgrade existing Azure Gen1 VMs to Gen2 (Trusted launch)', 'SCSI to NVMe',
v6 size docs, and the field lessons recorded in the VMReplacement README.
"""
from __future__ import annotations

import re
from dataclasses import asdict

from . import sizes

GO, ACTION, NOT_FEASIBLE, INCOMPLETE, OUT_OF_SCOPE = "GO", "ACTION_REQUIRED", "NOT_FEASIBLE", "INCOMPLETE", "OUT_OF_SCOPE"
_ORDER = [OUT_OF_SCOPE, NOT_FEASIBLE, ACTION, INCOMPLETE, GO]


def _spec_dict(s):
    return asdict(s) if s is not None and not isinstance(s, dict) else s


def os_profile(f: dict) -> dict:
    """Best-effort OS identification from guest data, instance view and image reference."""
    g = f.get("guest") or {}
    win = (f.get("os_type") or "").lower() == "windows"
    img = f.get("image") or {}
    text = " ".join(str(x) for x in (g.get("caption"), g.get("pretty"), g.get("distro_id"), g.get("version_id"),
                                       f.get("os_name"), f.get("os_version"), img.get("publisher"), img.get("offer"),
                                       img.get("sku")) if x).lower()
    p = {"windows": win, "text": text, "family": None, "version": None}
    if win:
        m = re.search(r"(2008|2012|2016|2019|2022|2025)", text)
        if m:
            p["family"], p["version"] = "windows-server", int(m.group(1))
            if p["version"] == 2012 and "r2" in text:
                p["version"] = 2012.5
        elif re.search(r"windows (10|11)|win10|win11|windows-10|windows-11", text):
            p["family"] = "windows-client"
        else:
            b = g.get("build")
            if b:
                p["family"] = "windows-server" if g.get("is_server", True) else "windows-client"
                p["version"] = {14393: 2016, 17763: 2019, 20348: 2022, 26100: 2025}.get(int(b), 2012 if b < 14393 else 2019)
        return p
    did = (g.get("distro_id") or "").lower()
    ver = g.get("version_id") or f.get("os_version") or ""
    for key, fam in (("ubuntu", "ubuntu"), ("rhel", "rhel"), ("red hat", "rhel"), ("redhat", "rhel"),
                     ("centos", "centos"), ("rocky", "rocky"), ("alma", "alma"), ("oracle", "oracle"), ("ol", "oracle"),
                     ("sles", "sles"), ("suse", "sles"), ("debian", "debian"), ("mariner", "azurelinux"),
                     ("azurelinux", "azurelinux"), ("azure linux", "azurelinux")):
        if (did and did == key) or (not did and key in text and len(key) > 2):
            p["family"] = fam
            break
    if not p["family"] and did:
        p["family"] = did
    m = re.search(r"(\d+)(?:[._](\d+))?", str(ver)) or re.search(r"(\d+)[._-](\d+)", img.get("sku") or "")
    if m:
        p["version"] = (int(m.group(1)), int(m.group(2) or 0))
    return p


# minimal versions known to boot on NVMe v6 (Microsoft 'supported OS for NVMe' list; verify before production)
LINUX_NVME_MIN = {"ubuntu": (20, 4), "rhel": (8, 6), "rocky": (8, 6), "alma": (8, 6), "oracle": (8, 8),
                  "sles": (15, 4), "debian": (11, 0)}
GEN1_UPGRADE_UNSUPPORTED_LINUX = {"debian", "azurelinux"}


class Verdict:
    def __init__(self, f, target):
        self.f, self.target = f, target
        self.items = []
        self.alts = []  # (size, reason)
        self.path = None
        self.flags = {}

    def add(self, kind, code, msg, alt=None, alt_reason=None):
        self.items.append({"kind": kind, "code": code, "message": msg})
        if alt:
            self.alts.append((alt, alt_reason or msg))

    def kinds(self, k):
        return [i for i in self.items if i["kind"] == k]


def decide(f: dict, target: str | None, row: dict | None = None, _depth: int = 0) -> dict:
    row = row or {}
    t = sizes.norm(target)
    v = Verdict(f, t)
    cur_name = sizes.norm(f.get("size"))
    live = f.get("region_specs") or None
    cs = f.get("current_spec") or sizes.get(cur_name, live)
    ts = sizes.get(t, live)
    offered = (t in live) if (live and t) else None
    osp = os_profile(f)
    win = osp["windows"]
    g = f.get("guest")
    gen = (f.get("hyperv_gen") or "V1").upper()
    sec = f.get("security_type") or "Standard"

    if not t:
        return _finish(v, f, None, cs, None, osp, forced=(OUT_OF_SCOPE, "No target size selected"))
    if not ts:
        v.add("blocker", "UNKNOWN_SIZE", f"Target size {t} is unknown (not in the region SKU list nor in the built-in catalogue)")
        return _finish(v, f, t, cs, ts, osp)
    if f.get("vmss_id"):
        return _finish(v, f, t, cs, ts, osp, forced=(OUT_OF_SCOPE, "VM belongs to a scale set (Databricks/AKS/VMSS) - migrate through the owning service"))
    if cur_name == t:
        return _finish(v, f, t, cs, ts, osp, forced=(OUT_OF_SCOPE, f"VM already runs {sizes.short(t)}"))
    listed = sizes.norm(row.get("size")) if row.get("size") else None
    if cur_name and listed and listed != cur_name and sizes.is_modern(cur_name) and not sizes.is_modern(listed):
        # spreadsheet row is stale: the VM was already moved off its retiring size
        return _finish(v, f, t, cs, ts, osp, forced=(OUT_OF_SCOPE,
            f"VM already runs {sizes.short(cur_name)}, a current-generation size (not retiring) - the spreadsheet still lists "
            f"{sizes.short(listed)}: already migrated, nothing to do. To move it again (e.g. v5 -> v6 after an OS upgrade), "
            "load it from a resource-ID CSV instead of the spreadsheet."))

    needs_gen2 = not ts.gen1_ok and gen == "V1"
    needs_nvme = ts.nvme_only and (f.get("controller") or "SCSI") != "NVMe"
    cur_temp = bool(cs.temp_gb) if cs else bool(re.search(r"yes", row.get("temp_disk") or "", re.I))
    cur_res = cs.resource_disk if cs else cur_temp
    # Azure refuses to resize a Windows VM between a size WITH a SCSI resource disk and a size WITHOUT one;
    # v6/v7 'd' sizes have an NVMe temp disk which does not count as a resource disk (MaxResourceVolumeMB=0).
    temp_cross = cur_res != ts.resource_disk
    v.flags.update(needs_gen2=needs_gen2, needs_nvme=needs_nvme, temp_cross=temp_cross, cur_temp=cur_temp,
                   win=win, secure_boot=True)
    fallback = sizes.v5_equivalent(t, want_temp=(cur_temp if win else bool(ts.temp_gb)))

    # ---------------------------------------------------------------- platform / Azure checks
    if f.get("ephemeral_os"):
        v.add("blocker", "EPHEMERAL_OS", "Ephemeral OS disk: cannot be snapshotted nor re-attached - redeploy from image instead (no rollback possible with this tool)")
    if f.get("os_disk") and not f["os_disk"].get("managed", True):
        v.add("action", "UNMANAGED_DISK", "Unmanaged (VHD) OS disk - convert the VM to managed disks first (az vm convert)")
    if any(not d.get("managed", True) for d in f.get("data_disks", [])):
        v.add("action", "UNMANAGED_DATA_DISK", "Unmanaged data disk(s) - convert to managed disks first")
    if offered is False or (ts.source == "azure" and not ts.available):
        why = ts.restriction or "not offered in this region for this subscription"
        v.add("blocker", "SKU_UNAVAILABLE", f"{sizes.short(t)} is not available in {f.get('location')} ({why})",
              alt=sizes.swap_vendor(t), alt_reason="Intel/AMD twin of the selected size")
        v.alts.append((fallback, "v5 equivalent"))
    zone = f.get("zone")
    if zone and ts.source == "azure" and ts.zones and str(zone) not in ts.zones:
        v.add("blocker", "ZONE", f"{sizes.short(t)} is not offered in availability zone {zone}",
              alt=sizes.swap_vendor(t), alt_reason="Intel/AMD twin (check zone)")
    nics = len(f.get("nics") or [])
    if nics > ts.max_nics:
        v.add("blocker", "NIC_LIMIT", f"VM has {nics} NICs, {sizes.short(t)} supports {ts.max_nics}",
              alt=sizes.bigger(t), alt_reason="next size up supports more NICs")
    nd = len(f.get("data_disks") or [])
    if nd > ts.max_data_disks:
        v.add("blocker", "DISK_LIMIT", f"VM has {nd} data disks, {sizes.short(t)} supports {ts.max_data_disks}",
              alt=sizes.bigger(t), alt_reason="next size up supports more data disks")
    prem = [d for d in ([f.get("os_disk") or {}] + (f.get("data_disks") or [])) if re.search(r"premium|ultra", str(d.get("sku") or ""), re.I)]
    if prem and not ts.premium_io:
        v.add("blocker", "PREMIUM_IO", f"{len(prem)} Premium/Ultra disk(s) but {sizes.short(t)} has no Premium storage support")
    if any(d.get("write_accel") for d in f.get("data_disks", [])):
        v.add("blocker", "WRITE_ACCEL", "Write Accelerator is enabled on a data disk (M-series only feature)")
    if any(d.get("shared") for d in f.get("data_disks", [])):
        v.add("warning", "SHARED_DISK", "Shared data disk(s) attached - coordinate with the other cluster nodes")
    if f.get("ultra_ssd"):
        v.add("warning", "ULTRA", "Ultra Disk compatibility enabled - verify the target size/zone supports Ultra Disks")
    if any(n.get("accel") for n in f.get("nics", [])) and not ts.accel_net:
        v.add("action", "ACCEL_NET", f"Accelerated Networking is enabled but not supported by {sizes.short(t)} - disable it first")
    for lk in f.get("locks") or []:
        if (lk.get("level") or "").lower() == "readonly":
            v.add("action", "LOCK_READONLY", f"ReadOnly lock '{lk['name']}' on {lk['scope']} - remove it for the migration window")
    q = f.get("quota")
    if q and q["limit"] and q["current"] + ts.vcpu > q["limit"]:
        v.add("action", "QUOTA", f"vCPU quota {q['family']}: {q['current']}/{q['limit']} used, {ts.vcpu} more needed - request a quota increase")
    if f.get("avset_id"):
        v.add("warning", "AVSET", "VM is in an availability set: if the target size is not on the current cluster, all VMs of the set must be deallocated (do the whole set in the same window)")
    if f.get("ppg_id"):
        v.add("warning", "PPG", "Proximity placement group: target size must be available in the same datacenter")
    if f.get("host_id"):
        v.add("blocker", "DEDICATED_HOST", "VM runs on a dedicated host: target size must match the host SKU")
    if (f.get("priority") or "").lower() == "spot":
        v.add("warning", "SPOT", "Spot VM - can be evicted during the migration")
    if f.get("capacity_reservation"):
        v.add("warning", "CAPRES", "Capacity reservation group associated - check the target size has a reservation")

    # ---------------------------------------------------------------- Gen1 -> Gen2 (Trusted Launch)
    staging = None
    if needs_gen2:
        if win:
            if osp["family"] == "windows-server" and osp["version"] and osp["version"] <= 2012.5:
                v.add("blocker", "OS_TOO_OLD", f"Windows Server {int(osp['version'])} is not supported by Trusted Launch / v6 (and is out of support)",
                      alt=fallback, alt_reason="v5 keeps Gen1 + SCSI; upgrade the OS before moving to v6/v7")
            elif osp["family"] == "windows-server" and osp["version"] == 2016:
                v.add("blocker", "WS2016_NO_MBR2GPT", "Windows Server 2016 cannot be upgraded Gen1 -> Gen2 (MBR2GPT unsupported). Workaround: in-place OS upgrade to 2019/2022, then re-assess",
                      alt=fallback, alt_reason="v5 keeps Gen1 + SCSI until the OS is upgraded")
            elif not osp["family"]:
                v.add("warning", "OS_UNKNOWN", "Windows version not identified - guest assessment required")
        else:
            if osp["family"] in GEN1_UPGRADE_UNSUPPORTED_LINUX:
                v.add("blocker", "LINUX_GEN1_UNSUPPORTED", f"{osp['family']}: Gen1 -> Trusted Launch upgrade is not supported (register at aka.ms/Gen1ToTLUpgrade)",
                      alt=fallback, alt_reason="v5 keeps Gen1 + SCSI")
            if not f.get("offline") and not (f.get("image") or {}).get("publisher"):
                v.add("warning", "CUSTOM_IMAGE", "VM not created from a Marketplace image: the Gen1 upgrade is only supported if the base image is Trusted Launch capable - the guest GPT/EFI checks decide")
        b = f.get("backup") or {}
        if b.get("protected") and b.get("policy_type") == "Standard":
            v.add("action", "BACKUP_STANDARD", f"Azure Backup uses a Standard policy ({b.get('policy')}) - migrate the VM to an Enhanced policy before Trusted Launch")
        elif b.get("protected") and b.get("policy_type") != "Enhanced":
            v.add("warning", "BACKUP_UNKNOWN", "Azure Backup protected - policy type not confirmed, it must be Enhanced for Trusted Launch")
        if f.get("asr"):
            v.add("action", "ASR", "Azure Site Recovery replication is enabled - disable it before the upgrade, re-protect afterwards")
        if f.get("ade") and win:
            v.add("action", "ADE_WINDOWS", "Azure Disk Encryption (BitLocker) on the OS volume - disable OS volume encryption before the upgrade, re-enable afterwards")
        if cs and (not cs.trusted_launch or "V2" not in cs.gens):
            staging = sizes.staging_size(cur_name, want_temp=cur_temp)
            v.add("info", "STAGING", f"{sizes.short(cur_name)} cannot run Trusted Launch: the VM is first resized to {sizes.short(staging)} (same temp-disk class), then upgraded")
    elif gen == "V2" and sec == "Standard" and ts.nvme_only:
        v.add("info", "GEN2_STANDARD", "Already Gen2 (security type Standard) - no Trusted Launch change needed")

    # ---------------------------------------------------------------- NVMe
    if needs_nvme:
        if win and osp["family"] == "windows-server" and osp["version"] and osp["version"] <= 2016 and not needs_gen2:
            v.add("blocker", "WIN_NVME_OS", f"Windows Server {int(osp['version'])} is not in the NVMe (v6) supported OS list",
                  alt=fallback, alt_reason="v5 supports SCSI")
        if not win:
            fam, ver = osp["family"], osp["version"]
            mn = LINUX_NVME_MIN.get(fam or "")
            if fam == "centos":
                v.add("blocker", "CENTOS", "CentOS is end-of-life and not supported on NVMe v6 sizes", alt=fallback, alt_reason="v5 supports SCSI")
            elif mn and ver and ver < mn:
                v.add("blocker", "LINUX_NVME_OS", f"{fam} {ver[0]}.{ver[1]} is older than the minimum NVMe-supported version ({mn[0]}.{mn[1]})",
                      alt=fallback, alt_reason="v5 supports SCSI")
            elif not fam and f.get("os_type") is None:
                v.add("warning", "OS_UNKNOWN", "OS type unknown (offline: not deducible from the VM name) - the live assessment reads it from Azure")
            elif not fam:
                v.add("warning", "OS_UNKNOWN", "Linux distribution not identified - guest assessment required")
            if f.get("ade"):
                v.add("blocker", "ADE_LINUX_NVME", "Azure Disk Encryption on Linux is not supported with NVMe",
                      alt=fallback, alt_reason="v5 supports SCSI with ADE (or move to encryption at host)")

    # ---------------------------------------------------------------- guest checks
    guest_needed = needs_gen2 or needs_nvme
    if f.get("os_type") is None and temp_cross and not guest_needed:
        v.add("incomplete", "OS_TYPE", "OS type unknown: if the VM is Windows, this change (size with <-> without a temp disk) "
              "needs a rebuild and guest preparation, not a plain resize - run the live assessment")
    if guest_needed and not g:
        why = "; ".join(f.get("errors") or []) or "guest data not collected"
        v.add("incomplete", "NO_GUEST", f"In-guest checks are mandatory for this path ({why})")
    if g and not g.get("ok", True) and g.get("errors"):
        v.add("incomplete", "GUEST_ERROR", "Guest assessment error: " + "; ".join(map(str, g.get("errors")))[:400])
    if g and win:
        if needs_gen2:
            ps = (g.get("partition_style") or "").upper()
            if ps == "MBR":
                if not g.get("mbr2gpt_present"):
                    v.add("blocker", "NO_MBR2GPT", "MBR2GPT.exe not present in the guest (Windows too old)", alt=fallback, alt_reason="v5 keeps Gen1")
                elif (g.get("partition_count") or 0) > 3:
                    v.add("blocker", "MBR_4_PARTITIONS", f"OS disk has {g.get('partition_count')} partitions; MBR2GPT supports at most 3",
                          alt=fallback, alt_reason="v5 keeps Gen1 (or rebuild the OS disk layout)")
                elif g.get("mbr2gpt_validate_ok") is False:
                    tail = (g.get("mbr2gpt_log_tail") or g.get("mbr2gpt_output") or "")[-300:]
                    v.add("blocker", "MBR2GPT_VALIDATE", "MBR2GPT /validate failed: " + tail +
                          " | Remediation: powercfg /h off, move pagefile off C:, vssadmin delete shadows /for=C: /all, "
                          "Defrag C: /U /V, reboot, then re-assess", alt=fallback, alt_reason="v5 keeps Gen1 if the disk layout cannot be fixed")
            elif ps == "GPT":
                v.add("info", "ALREADY_GPT", "OS disk already GPT")
            if g.get("bitlocker_on"):
                v.add("action", "BITLOCKER", f"BitLocker active on C: ({g.get('bitlocker_c')}) - suspend/disable before the upgrade")
            if g.get("hiberfil"):
                v.add("info", "HIBERFIL", "hiberfil.sys present - the preparation disables hibernation (it blocks the MBR2GPT shrink)")
        if needs_nvme and g.get("stornvme_present") is False:
            v.add("blocker", "NO_STORNVME", "stornvme.sys driver missing in the guest - cannot boot on NVMe", alt=fallback, alt_reason="v5 supports SCSI")
        if needs_nvme and g.get("stornvme_start") not in (0, None):
            v.add("info", "STORNVME", f"stornvme Start={g.get('stornvme_start')} - the preparation sets it to 0 (boot)")
        cfree = g.get("c_free_gb") or 0
        if cfree and cfree < 2:
            v.add("action", "C_FULL", f"Only {cfree} GB free on C: - free some space first")
        move_pf = needs_nvme or (temp_cross and cur_temp)
        if move_pf and g.get("pagefile_on_temp"):
            need = min(ts.mem_gb, 16) + 2
            msg = "Page file is on D: (temp disk) - the preparation moves it to C: (reboot)"
            if cfree and cfree < need:
                v.add("action", "PAGEFILE_SPACE", f"{msg}, but C: has only {cfree} GB free (~{need:g} GB needed)")
            else:
                v.add("info", "PAGEFILE", msg)
        if g.get("d_on_boot_disk"):
            v.add("warning", "D_SYSTEM_RESERVED", f"D: is a partition of the OS disk ({g.get('d_label') or 'no label'}, {g.get('d_size_gb')} GB) - "
                  "typically the old 'System Reserved' partition left with a drive letter after MBR2GPT. Remove its letter "
                  "(Remove-PartitionAccessPath) so D: is free for the temp/data disk")
        elif g.get("d_user_items"):
            v.add("warning", "TEMP_DATA", "Files on the temp disk D: are lost at deallocation/resize - copy them elsewhere first if needed: " + ", ".join(g["d_user_items"][:8]))
        if g.get("pending_reboot"):
            v.add("warning", "PENDING_REBOOT", "A Windows reboot is pending - reboot and patch before the migration window")
    if g and not win:
        if needs_gen2:
            if (g.get("pttype") or "").lower() not in ("gpt",):
                v.add("blocker", "LINUX_MBR", f"Boot disk partition table is '{g.get('pttype')}', GPT is required for Gen2",
                      alt=fallback, alt_reason="v5 keeps Gen1")
            if not g.get("efi_partition"):
                v.add("blocker", "LINUX_NO_EFI", "No EFI system partition on the boot disk", alt=fallback, alt_reason="v5 keeps Gen1")
            elif g.get("efi_in_fstab") != "yes":
                v.add("action", "LINUX_EFI_FSTAB", "/boot/efi is not in /etc/fstab - add it before the upgrade")
            taint = int(g.get("tainted") or 0) if str(g.get("tainted") or "0").isdigit() else 0
            if (g.get("unsigned_modules") or "").strip() or g.get("dkms") or taint & 8192:
                v.flags["secure_boot"] = False
                v.add("warning", "UNSIGNED_MODULES", "Unsigned / out-of-tree kernel modules detected (" + (g.get("unsigned_modules") or g.get("dkms") or "taint") [:120] + ") - Trusted Launch will be enabled with Secure Boot OFF")
        if needs_nvme:
            if g.get("initramfs_tool") == "none":
                v.add("blocker", "NO_INITRAMFS_TOOL", "No dracut / update-initramfs found - cannot add the NVMe drivers", alt=fallback, alt_reason="v5 supports SCSI")
            if str(g.get("fstab_sdx") or "0") not in ("", "0"):
                v.add("action", "FSTAB_SDX", "/etc/fstab uses /dev/sdX names (they change on NVMe) - switch to UUID= or /dev/disk/azure/*: " + (g.get("fstab_sdx_lines") or "")[:200])
            if g.get("initramfs_nvme") != "OK" or g.get("initramfs_pci_hyperv") != "OK":
                v.add("info", "INITRAMFS", "nvme / pci_hyperv not yet in the initramfs - the preparation rebuilds it and verifies before deallocating")
            if g.get("resource_disk_items"):
                v.add("warning", "TEMP_DATA", "Files on the resource (temp) disk will be lost: " + g["resource_disk_items"][:200])

    # ---------------------------------------------------------------- path
    rebuild = win and temp_cross
    if rebuild:
        if any((lk.get("level") or "").lower() == "cannotdelete" for lk in f.get("locks") or []):
            v.add("action", "LOCK_DELETE", "CanNotDelete lock present - the rebuild path deletes/recreates the VM object (disks and NICs are kept)")
        twin = sizes.with_temp_disk(t, cur_res)
        twin_spec = sizes.get(twin, live) if twin else None
        ok_twin = twin if twin and twin_spec and twin_spec.resource_disk == cur_res else None
        v.add("warning", "REBUILD", "Windows cannot be resized in place between a size WITH and WITHOUT a SCSI resource (temp) disk "
              "- the v6/v7 NVMe temp disk does not count as a resource disk: the VM object is recreated from the same OS disk, "
              "data disks and NICs (same name). VM extensions must be re-deployed and Azure Backup re-checked.",
              alt=ok_twin, alt_reason="same size with the same resource-disk class allows a simple in-place resize")
    else:
        if any((lk.get("level") or "").lower() == "cannotdelete" for lk in f.get("locks") or []):
            v.add("warning", "LOCK_DELETE", "CanNotDelete lock present - a rollback (recreate from snapshot) would require removing it")
    if needs_gen2 or needs_nvme:
        v.path = "modernize-rebuild" if rebuild else "modernize-inplace"
    else:
        v.path = "rebuild" if rebuild else "resize"
    v.flags["staging"] = staging
    if not needs_gen2 and not needs_nvme and not rebuild and gen == "V1" and ts.gen1_ok:
        v.add("info", "GEN1_KEPT", "Target supports Gen1 + SCSI: simple resize, no guest change")

    # ---------------------------------------------------------------- sizing sanity
    if cs:
        if ts.mem_gb < cs.mem_gb:
            peak = row.get("mem_peak")
            used = (peak or 0) / 100 * cs.mem_gb
            sev = "warning"
            v.add(sev, "LESS_RAM", f"Target RAM {ts.mem_gb:g} GB < current {cs.mem_gb:g} GB" + (f" (peak {peak}% = {used:.1f} GB)" if peak is not None else ""))
        if ts.vcpu < cs.vcpu:
            v.add("warning", "LESS_CPU", f"Target vCPU {ts.vcpu} < current {cs.vcpu}" + (f" (CPU peak {row.get('cpu_peak')}%)" if row.get("cpu_peak") is not None else ""))
        if not cs.temp_gb and ts.temp_gb:
            v.add("info", "ADDS_TEMP", "Target adds a temp disk (more expensive) - a size without 'd' may be enough")
    if ts.nvme_only and ts.temp_gb:
        v.add("info", "NVME_TEMP_RAW", "On v6 the NVMe temp disk is presented RAW: it must be formatted at each start/redeploy (Windows: Initialize-Disk; Linux: cloud-init / waagent)")
    if ts.source == "builtin":
        v.add("info", "OFFLINE_SPEC", "Target capabilities from the built-in catalogue (live SKU data not available)")
    return _finish(v, f, t, cs, ts, osp, _depth=_depth, row=row)


def _finish(v: Verdict, f, t, cs, ts, osp, forced=None, _depth=0, row=None):
    if forced:
        status, reason = forced
        v.add("info", "SCOPE", reason)
    elif v.kinds("blocker"):
        status = NOT_FEASIBLE
    elif v.kinds("action"):
        status = ACTION
    elif v.kinds("incomplete"):
        status = INCOMPLETE
    else:
        status = GO
    alt, alt_reason = None, None
    if status in (NOT_FEASIBLE, ACTION) or (status == GO and v.flags.get("temp_cross") and v.flags.get("win")):
        tried = set([t])
        for cand, why in v.alts:
            if not cand or cand in tried:
                continue
            tried.add(cand)
            if _depth == 0:
                sub = decide(f, cand, row or {}, _depth=1)
                if sub["status"] in (NOT_FEASIBLE, OUT_OF_SCOPE):
                    continue
            alt, alt_reason = cand, why
            break
    plan = build_plan(f, v, t, cs) if status in (GO, ACTION, INCOMPLETE) and t else []
    from .discover import price_impact, end_of_life  # local import: discover is not needed by the rules core
    price = price_impact(f.get("size"), t, f.get("location") or (row or {}).get("location"))
    eol = end_of_life(f.get("size"), t)
    if _depth == 0:
        v.add("info", "PRICE_2027", "Price: " + price["summary"])
        if eol["current"]:
            v.add("info", "EOL", "End of life: " + eol["current"]["summary"])
        if eol["target"]:
            v.add("warning", "TARGET_EOL", f"Target {sizes.short(t)} is itself retiring: " + eol["target"]["summary"])
    return {
        "vm": f.get("name"), "resource_group": f.get("resource_group"), "subscription_id": f.get("subscription_id"),
        "current_size": f.get("size"), "target": t, "status": status, "path": v.path,
        "os": {k: osp.get(k) for k in ("windows", "family", "version")},
        "generation": f.get("hyperv_gen"), "security_type": f.get("security_type"), "controller": f.get("controller"),
        "flags": v.flags, "blockers": v.kinds("blocker"), "actions": v.kinds("action"),
        "incomplete": v.kinds("incomplete"), "warnings": v.kinds("warning"), "info": v.kinds("info"),
        "alternative": alt, "alternative_reason": alt_reason, "plan": plan,
        "target_spec": _spec_dict(ts), "current_spec": _spec_dict(cs), "price_impact": price,
        "end_of_life": eol, "power_state": f.get("power_state"), "load": f.get("load"),
    }


def build_plan(f, v: Verdict, t, cs) -> list:
    """Ordered steps executed by migrate.py (also printed in dry-run)."""
    fl = v.flags
    win = fl.get("win")
    steps = [
        ("precheck", "Re-read the VM and confirm the assessment is still valid"),
        ("export", "Export VM, NIC and disk configuration (JSON) + write the rollback plan"),
        ("snapshot", "Incremental snapshots of the OS disk and every data disk (verified 100% complete)"),
        ("restore_point", "Optional application-consistent VM restore point (non-blocking)"),
        ("detach_options", "Set deleteOption=Detach on OS disk, data disks and NICs (protects them on delete)"),
    ]
    guest = fl.get("needs_gen2") or fl.get("needs_nvme") or (fl.get("temp_cross") and win)
    if guest and win:
        steps.append(("guest_win_a", "Guest prep A: stornvme Start=0, page file to C:, hibernation off"))
        steps.append(("restart", "Restart the VM so the page-file / hibernation change applies"))
        if fl.get("needs_gen2"):
            steps.append(("guest_win_b", "Guest prep B: MBR2GPT /validate then /convert (point of no return for Gen1 boot)"))
    if guest and not win and fl.get("needs_nvme"):
        steps.append(("guest_linux", "Guest prep: initramfs with nvme + pci_hyperv, nvme_core.io_timeout, LVM rd.lvm.vg, verify (abort if not ready)"))
    steps.append(("deallocate", "Deallocate the VM"))
    if fl.get("staging"):
        steps.append(("resize_staging", f"Resize to the staging size {sizes.short(fl['staging'])} (Trusted Launch capable)"))
    if fl.get("needs_gen2"):
        sb = "on" if fl.get("secure_boot", True) else "OFF"
        steps.append(("trusted_launch", f"Enable Trusted Launch (Gen2) - Secure Boot {sb}, vTPM on"))
    if fl.get("needs_nvme"):
        steps.append(("tag_nvme", "Tag the OS disk: supportedCapabilities.diskControllerTypes='SCSI, NVMe'"))
    if v.path in ("rebuild", "modernize-rebuild"):
        steps.append(("rebuild", f"Delete the VM object (disks/NICs kept) and recreate it as {sizes.short(t)}"
                                 + (" with NVMe controller" if fl.get("needs_nvme") else "") + "; reattach data disks with the same LUN/caching"))
    elif fl.get("needs_nvme"):
        steps.append(("resize_nvme", f"Resize to {sizes.short(t)} + diskControllerType=NVMe (single update)"))
    else:
        steps.append(("resize", f"Resize to {sizes.short(t)}"))
    steps += [
        ("start", "Start the VM and wait for the VM agent (Ready)"),
        ("post_check", "Post-migration guest check (disks online, fstab mounted, services, secure boot)"),
        ("restore_options", "Restore the original deleteOption values"),
    ]
    return [{"id": i, "title": tt} for i, tt in steps]
