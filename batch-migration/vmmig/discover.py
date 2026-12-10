"""Tenant discovery: subscriptions -> VMs -> price impact, proposed targets, NICs and disks (+ disk migration effort).

Read-only. Uses Azure Resource Graph (through `az rest`, no CLI extension needed) and, optionally,
`az vm list-skus` to check that the proposed targets are offered in the VM region.

Price impact rules (Azure Service Health advisory "Action required: Prepare for specific Azure VM series and
Azure Storage service price updates in seven Azure regions globally", relayed on Microsoft Q&A 6025662 / 6026564):
  * from 1 February 2027 VM prices increase in 7 regions (REGION_INCREASE_2027) for every series EXCEPT the
    series listed in EXCLUDED_SERIES_2027;
  * the v1 / v2 series excluded above are subject to the separate legacy v1/v2 price update, in every region.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import tempfile

from . import sizes
from .azcli import Az, AzError

ARG_URL = "https://management.azure.com/providers/Microsoft.ResourceGraph/resources?api-version=2022-10-01"
EFFECTIVE_2027 = "2027-02-01"
SOURCE_2027 = "https://learn.microsoft.com/answers/questions/6025662"

REGION_INCREASE_2027 = {
    "westeurope": 9, "northeurope": 17, "francecentral": 11, "francesouth": 11,
    "norwayeast": 9, "norwaywest": 9, "southeastasia": 8,
}
EXCLUDED_SERIES_2027 = {
    "v1": ["Bv1", "D", "Ds", "F", "Fs", "G", "Gs", "L", "NP", "HCS"],
    "v2": ["Av2", "Amv2", "Dv2", "Dsv2", "Fsv2", "Lsv2"],
    "v7": ["Dsv7", "Ddsv7", "Dlsv7", "Dldsv7", "Esv7", "Edsv7"],
}
_EXCL_V2 = {s.lower() for s in EXCLUDED_SERIES_2027["v2"]}
_EXCL_V7 = {s.lower() for s in EXCLUDED_SERIES_2027["v7"]}
# v1 families named in the advisory (L v1 sizes are 'L4s'..; NP = 'NP10s'..; HCS = 'HC44rs')
_EXCL_V1_FAMILIES = {"B", "D", "DS", "F", "FS", "G", "GS", "L", "NP", "HC"}
_V1_NAME_RE = re.compile(r"^(?:Standard_)?([A-Z]+)(\d+)(-\d+)?([a-z]*)$")

IMPACT_REGIONAL, IMPACT_LEGACY, IMPACT_NONE = "REGIONAL_2027", "LEGACY_V1V2", "NOT_IMPACTED"


# --------------------------------------------------------------------------- series / impact
def series(size: str | None) -> dict | None:
    """'Standard_DS2_v2' -> {'family':'DS','feat':'','ver':2,'name':'DSv2'}; v1 names have ver 1."""
    n = sizes.norm(size)
    if not n:
        return None
    p = sizes.parse(n)
    if not p:
        m = _V1_NAME_RE.match(n)
        if not m:
            return None
        p = {"family": m.group(1), "num": int(m.group(2)), "feat": m.group(4) or "", "ver": 1}
    feat = p["feat"]
    if p["family"] == "B" and p["ver"] == 1:
        name = "Bv1"
    else:
        name = f"{p['family']}{feat}" + (f"v{p['ver']}" if p["ver"] > 1 else "")
    return {"family": p["family"], "feat": feat, "ver": p["ver"], "num": p["num"], "name": name}


def _excluded_2027(s: dict) -> bool:
    if s["ver"] == 1:
        return s["family"].upper() in _EXCL_V1_FAMILIES
    key = f"{s['family']}{s['feat']}v{s['ver']}".lower()
    return key in _EXCL_V2 if s["ver"] == 2 else key in _EXCL_V7 if s["ver"] == 7 else False


def is_legacy_v1v2(size: str | None) -> bool:
    """v1 sizes and the v2 series named in the advisory (Av2, Amv2, Dv2, Dsv2, Fsv2, Lsv2) - not Bsv2 / Basv2."""
    s = series(size)
    if not s:
        return False
    if s["ver"] == 1:
        return True
    return s["ver"] == 2 and f"{s['family']}{s['feat']}v2".lower() in _EXCL_V2


def impact(size: str | None, location: str | None) -> dict:
    """Price impact of one VM size in one region."""
    s = series(size)
    loc = (location or "").lower().replace(" ", "")
    pct = REGION_INCREASE_2027.get(loc)
    out = {"series": s["name"] if s else None, "codes": [], "regional_pct": None, "excluded_2027": False,
           "summary": ""}
    if not s:
        out["summary"] = "unknown size naming - check manually"
        return out
    excluded = _excluded_2027(s)
    out["excluded_2027"] = excluded
    msgs = []
    if is_legacy_v1v2(size):
        out["codes"].append(IMPACT_LEGACY)
        msgs.append(f"{s['name']} is a legacy v1/v2 series (legacy v1/v2 price update, any region)")
    if pct and not excluded:
        out["codes"].append(IMPACT_REGIONAL)
        out["regional_pct"] = pct
        msgs.append(f"+{pct}% in {loc} from {EFFECTIVE_2027} (series not in the exclusion list)")
    elif pct and excluded:
        msgs.append(f"{s['name']} is excluded from the {loc} regional increase")
    if not out["codes"]:
        out["codes"] = [IMPACT_NONE]
        msgs = msgs or ["not in an impacted region and not a legacy v1/v2 series"]
    out["summary"] = "; ".join(msgs)
    return out


# --------------------------------------------------------------------------- retirement (end of life)
RETIREMENT_SOURCE = ("https://learn.microsoft.com/azure/virtual-machines/sizes/lifecycle/"
                     "retirements-and-capacity-restrictions")
_U = "https://azure.microsoft.com/updates?id="
# series name as returned by series() (lowercase) -> (planned retirement date, status, announcement URL)
RETIREMENTS = {
    **{k: ("2028-05-01", "Announced", _U + "485569") for k in ("d", "ds", "dv2", "dsv2", "ls")},
    **{k: ("2028-11-15", "Announced", _U + "500682")
       for k in ("av2", "amv2", "bv1", "f", "fs", "fsv2", "g", "gs", "lsv2")},
    **{k: ("2029-11-15", "Announced", RETIREMENT_SOURCE) for k in ("dv3", "dsv3", "ev3", "esv3")},
    "a": ("2024-08-31", "Retired", "https://learn.microsoft.com/azure/virtual-machines/sizes/lifecycle/retirement/"
                                   "av1-series-retirement"),
    "dcsv2": ("2026-06-30", "Retired", RETIREMENT_SOURCE),
    "dcsv3": ("2029-10-31", "Announced", RETIREMENT_SOURCE), "dcdsv3": ("2029-10-31", "Announced", RETIREMENT_SOURCE),
    "ncsv3": ("2025-09-30", "Retired", RETIREMENT_SOURCE), "ncv3": ("2025-09-30", "Retired", RETIREMENT_SOURCE),
    "ncrsv3": ("2025-09-30", "Retired", RETIREMENT_SOURCE),
    "nvsv3": ("2026-09-30", "Announced", _U + "516070"), "nvasv4": ("2026-09-30", "Announced", _U + "516070"),
    "nps": ("2027-05-31", "Announced", _U + "548497"),
    "hcrs": ("2027-05-31", "Announced", RETIREMENT_SOURCE), "hbrsv2": ("2027-05-31", "Announced", RETIREMENT_SOURCE),
}
RETIREMENT_SIZES = {n.lower(): ("2027-03-31", "Announced", RETIREMENT_SOURCE) for n in (
    "Standard_M192idms_v2", "Standard_M192ids_v2", "Standard_M192ims_v2", "Standard_M192is_v2")}
_CC_V5 = re.compile(r"^Standard_(DC|EC)\d+a(d)?s_cc_v5$", re.I)
_BASIC_A = re.compile(r"^(Standard|Basic)_A\d+$", re.I)


def retirement(size: str | None, today: str | None = None) -> dict | None:
    """Announced end-of-life (retirement) of a VM size, or None when no retirement date is published."""
    n = sizes.norm(size) or (size or "")
    hit = RETIREMENT_SIZES.get(n.lower())
    name = sizes.short(n)
    if not hit and _CC_V5.match(n):
        hit, name = ("2026-09-01", "Retired", RETIREMENT_SOURCE), "DC/EC cc_v5"
    if not hit and _BASIC_A.match(size or ""):
        hit, name = RETIREMENTS["a"], "A (v1)"
    if not hit:
        s = series(n)
        if s and s["name"].lower() in RETIREMENTS:
            hit, name = RETIREMENTS[s["name"].lower()], s["name"]
    if not hit:
        return None
    date, status, url = hit
    today = str(today or datetime.date.today().isoformat())
    if date <= today:
        status = "Retired"
    days = (datetime.date.fromisoformat(date) - datetime.date.fromisoformat(today)).days
    msg = (f"{name} series retired on {date}" if status == "Retired"
           else f"{name} series retirement announced: end of life on {date} ({days} days left)")
    return {"date": date, "status": status, "series": name, "days_left": days, "url": url, "summary": msg}


def end_of_life(current: str | None, target: str | None = None) -> dict:
    """Published retirement of the current and target sizes (None when no date is announced)."""
    return {"current": retirement(current), "target": retirement(target) if target else None,
            "source": RETIREMENT_SOURCE}


def price_impact(current: str | None, target: str | None, location: str | None) -> dict:
    """Feb-2027 price impact of a VM (current size) and of its chosen target size in the VM region."""
    cur = impact(current, location)
    tgt = impact(target, location) if target else None
    codes = [c for c in cur["codes"] if c != IMPACT_NONE]
    loc = (location or "").lower().replace(" ", "") or None
    parts = []
    if IMPACT_LEGACY in codes:
        parts.append("legacy v1/v2 price update")
    if IMPACT_REGIONAL in codes:
        parts.append(f"+{cur['regional_pct']}% regional increase in {loc}")
    if not loc:
        summary = ("legacy v1/v2 price update (region unknown: regional increase not evaluated)" if codes
                   else "region unknown: regional increase not evaluated")
    elif codes:
        summary = f"{sizes.short(sizes.norm(current))} is impacted from {EFFECTIVE_2027}: " + " + ".join(parts)
    else:
        summary = f"{sizes.short(sizes.norm(current) or '?')} is not impacted by the {EFFECTIVE_2027} price changes"
    if tgt:
        tn = sizes.short(sizes.norm(target))
        if IMPACT_REGIONAL in tgt["codes"]:
            summary += f"; target {tn} is also subject to the +{tgt['regional_pct']}% regional increase"
        elif IMPACT_LEGACY in tgt["codes"]:
            summary += f"; target {tn} is itself a legacy v1/v2 size"
        elif tgt.get("excluded_2027") and loc in REGION_INCREASE_2027:
            summary += f"; target {tn} is excluded from the regional increase"
        else:
            summary += f"; target {tn} is not impacted"
    return {"impacted": bool(codes), "codes": codes or [IMPACT_NONE], "regional_pct": cur["regional_pct"],
            "legacy": IMPACT_LEGACY in codes, "regional": IMPACT_REGIONAL in codes, "location": loc,
            "target_codes": tgt["codes"] if tgt else None, "target_regional_pct": tgt["regional_pct"] if tgt else None,
            "effective": EFFECTIVE_2027, "source": SOURCE_2027, "summary": summary}


# --------------------------------------------------------------------------- target proposal
_RATIO = {"D": 4, "DS": 4, "E": 8, "F": 2, "FS": 2, "A": 2, "L": 8, "G": 14, "GS": 14, "B": 4}
# v1 / v2 D, DS and G names do not encode the vCPU count (D11 = 2 vCPU memory-optimised, G1 = 2 vCPU ...)
_D_LEGACY = {1: (1, 3.5), 2: (2, 7), 3: (4, 14), 4: (8, 28), 5: (16, 56),
             11: (2, 14), 12: (4, 28), 13: (8, 56), 14: (16, 112), 15: (20, 140)}
_G_LEGACY = {1: (2, 28), 2: (4, 56), 3: (8, 112), 4: (16, 224), 5: (32, 448)}


def estimate_spec(size: str | None, live: dict | None = None):
    """SizeSpec from live SKUs, the built-in catalogue, or a naming heuristic (D=4, E=8, F=2 GiB/vCPU).

    Constrained-core sizes (DS11-1_v2) are sized like their base size (same memory, all vCPUs licensed)."""
    n = sizes.norm(size)
    base = re.sub(r"-\d+(?=[a-z]*(_v\d+)?$)", "", n or "")
    sp = sizes.get(n, live) if n == base else (sizes.get(base, live) or sizes.get(n, live))
    if sp:
        return sp
    s = series(base or size)
    if not s or s["family"].upper() not in _RATIO:
        return None
    fam, feat = s["family"].upper(), s["feat"]
    temp = 1 if ("d" in feat or s["ver"] <= 3) else 0
    if fam in ("D", "DS") and s["ver"] <= 2 and s["num"] in _D_LEGACY:
        v, m = _D_LEGACY[s["num"]]
        return sizes.SizeSpec(base, v, m, temp)
    if fam in ("G", "GS") and s["num"] in _G_LEGACY:
        v, m = _G_LEGACY[s["num"]]
        return sizes.SizeSpec(base, v, m, temp)
    ratio = _RATIO[fam]
    if "m" in feat and fam == "A":
        ratio = 8
    if "l" in feat and fam == "D":
        ratio = 2
    return sizes.SizeSpec(base, s["num"], s["num"] * ratio, temp)


def _vstep(v):
    return next((x for x in (2, 4, 8, 16, 32, 48, 64, 96) if x >= max(2, v)), 96)


def propose_targets(size: str | None, os_type: str | None = None, location: str | None = None,
                    live: dict | None = None) -> list:
    """Ordered list of candidate target sizes for one VM (best first)."""
    s = series(size)
    spec = estimate_spec(size, live)
    if not s or not spec or not spec.vcpu:
        return []
    win = (os_type or "").lower() == "windows"
    temp = bool(spec.temp_gb)
    ratio = spec.mem_gb / spec.vcpu
    v = _vstep(spec.vcpu)
    pairs = []
    if s["family"].upper() == "B" and s["ver"] == 1:
        kind = "ts" if ratio <= 1 else "ls" if ratio <= 2 else "s"
        bv = max(2, v) if v <= 32 else 32
        pairs += [(f"Standard_B{bv}{kind}_v2", "Bsv2 Intel (Gen1/SCSI ok, no temp disk)"),
                  (f"Standard_B{bv}a{kind}_v2", "Basv2 AMD (Gen1/SCSI ok, no temp disk)")]
    elif s["family"].upper() == "L":
        lv = max(8, v)
        pairs += [(f"Standard_L{lv}s_v3", "Lsv3 Intel storage-optimised (local NVMe data disks)"),
                  (f"Standard_L{lv}as_v3", "Lasv3 AMD storage-optimised (local NVMe data disks)")]
    else:
        fam, l = ("E", "") if ratio >= 7 else ("D", "l" if ratio <= 2.5 else "")
        per_vcpu = 8 if fam == "E" else 2 if l else 4
        v = _vstep(max(spec.vcpu, -(-spec.mem_gb // per_vcpu)))  # never less RAM than today
        d = "d" if temp else ""
        nd = "" if temp else "d"
        pairs += [
            (f"Standard_{fam}{v}{l}{d}s_v7", "v7 Intel (excluded from the 2027 regional increase)"),
            (f"Standard_{fam}{v}a{l}{d}s_v6", "v6 AMD"),
            (f"Standard_{fam}{v}{l}{d}s_v6", "v6 Intel"),
        ]
        if s["family"].upper() in ("F", "FS") or (fam == "D" and l == "l"):
            pairs.append((f"Standard_F{v}als_v6", "Falsv6 AMD compute (no temp disk)"))
        if not win:  # Windows cannot cross the temp-disk boundary in place; Linux can
            pairs.append((f"Standard_{fam}{v}{l}{nd}s_v7", "v7 Intel, " + ("no temp disk" if temp else "with temp disk")))
        v5 = sizes.v5_equivalent(pairs[1][0], want_temp=temp)
        if v5:
            pairs.append((v5, "v5 fallback (Gen1/SCSI ok, in-place resize)"))
    out, seen = [], set()
    loc = (location or "").lower()
    for name, label in pairs:
        n = sizes.norm(name)
        if not n or n in seen or n == sizes.norm(size):
            continue
        seen.add(n)
        ts = sizes.get(n, live)
        imp = impact(n, loc)
        c = {"size": n, "short": sizes.short(n), "label": label,
             "vcpu": ts.vcpu if ts else None, "mem_gb": ts.mem_gb if ts else None, "temp_gb": ts.temp_gb if ts else None,
             "needs_gen2_nvme": bool(ts and ts.nvme_only), "regional_pct": imp["regional_pct"],
             "excluded_2027": imp["excluded_2027"], "available": None, "restriction": ""}
        c["desc"] = (f"{ts.vcpu} vCPU / {ts.mem_gb:g} GiB / temp {ts.temp_gb or 0} GiB" if ts else "spec not in catalogue") + (
            f" / +{imp['regional_pct']}% here from 2027-02" if imp["regional_pct"] else "")
        if live:
            lv = live.get(n)
            c["available"] = bool(lv and lv.available)
            c["restriction"] = (lv.restriction if lv else "not offered in this region")
        out.append(c)
    if live:
        out.sort(key=lambda c: not c["available"])  # stable: keeps preference order among available ones
    return out


def targets_note(r: dict) -> str:
    """Why a VM to modernize has no automatic target proposal ('' when it has one or needs none)."""
    if not r.get("modernize") or r.get("targets"):
        return ""
    if r.get("vmss"):
        return "VM scale set instance: change the size in the scale set model"
    return (f"No automatic proposal for the {r.get('series') or '?'} series (specialised GPU / HPC / confidential / "
            f"memory-optimised or unknown size): choose its successor from the retirement guide ({RETIREMENT_SOURCE})")


# --------------------------------------------------------------------------- disks
DISK_TYPES = {
    "Premium_LRS": "Premium SSD (LRS)", "Premium_ZRS": "Premium SSD (ZRS)", "PremiumV2_LRS": "Premium SSD v2",
    "StandardSSD_LRS": "Standard SSD (LRS)", "StandardSSD_ZRS": "Standard SSD (ZRS)",
    "Standard_LRS": "Standard HDD", "UltraSSD_LRS": "Ultra Disk",
}
EFFORT_ORDER = ["None", "Low", "Medium", "High", "Blocker"]


def _max_effort(a, b):
    return a if EFFORT_ORDER.index(a) >= EFFORT_ORDER.index(b) else b


def disk_effort(disk: dict, role: str, vm: dict) -> dict:
    """Effort to carry one disk over to a v6/v7 (Gen2 + NVMe) target. v5/Bsv2 fallbacks keep disks unchanged."""
    eff, why = "None", []

    def add(level, msg):
        nonlocal eff
        eff = _max_effort(eff, level)
        why.append(msg)

    sku = disk.get("sku") or ""
    win = (vm.get("os_type") or "").lower() == "windows"
    if disk.get("unmanaged"):
        add("High", "unmanaged VHD disk - convert the VM to managed disks first (az vm convert)")
    if disk.get("ephemeral"):
        add("High", "ephemeral OS disk - no snapshot / reattach possible, the VM must be redeployed from its image")
    if disk.get("write_accel"):
        add("Blocker", "Write Accelerator enabled (M-series only) - not supported on D/E/F v5/v6/v7")
    if (disk.get("max_shares") or 1) > 1:
        add("High", f"shared disk (maxShares={disk['max_shares']}) - coordinate with every cluster node in one window")
    if disk.get("ade"):
        add("High" if not win else "Medium",
            "Azure Disk Encryption - " + ("not supported with NVMe on Linux (use encryption at host / SSE+CMK)" if not win
                                          else "disable OS-volume encryption before the Gen2 upgrade, re-enable after"))
    if sku == "UltraSSD_LRS":
        add("Medium", "Ultra Disk - target size and zone must support Ultra; snapshots are slower (background copy)")
    if sku == "PremiumV2_LRS":
        add("Low", "Premium SSD v2 - zonal VM required on the target; incremental snapshot uses background copy")
    if role == "os" and not disk.get("ephemeral") and not disk.get("unmanaged"):
        if (disk.get("hyperv_gen") or vm.get("hyperv_gen") or "V1").upper() == "V1":
            add("Medium", "Gen1 OS disk - Gen1 -> Gen2 (Trusted Launch) upgrade"
                + (" + MBR2GPT in the guest" if win else " (needs GPT + EFI partition)"))
        caps = (disk.get("controllers") or "")
        if "NVMe" in caps:
            why.append("OS disk tagged NVMe-capable by its image - guest drivers still to be confirmed by Assess")
        else:
            add("Low", "OS disk not tagged NVMe-capable - tag supportedCapabilities.diskControllerTypes='SCSI, NVMe' "
                       "and prepare the guest (stornvme / initramfs nvme + pci_hyperv)")
    elif role == "data" and not disk.get("unmanaged"):
        add("Low", "data disk re-presented as an NVMe namespace - "
                   + ("check drive letters / SAN policy after start" if win else "fstab must use UUID= or /dev/disk/azure/* (not /dev/sdX)"))
    if (disk.get("size_gb") or 0) >= 4096:
        why.append(f"large disk ({disk['size_gb']} GiB) - first full snapshot copy can take hours")
    if sku == "Standard_LRS":
        why.append("Standard HDD - supported on v6/v7, but consider Standard/Premium SSD for the new size")
    if not why:
        why.append("no change needed")
    return {"effort": eff, "reasons": why}


# --------------------------------------------------------------------------- Resource Graph
def arg_query(az: Az, query: str, subscriptions: list[str], page: int = 1000) -> list[dict]:
    """Run a Resource Graph query over the subscriptions (batched by 1000, paged with $skipToken)."""
    out = []
    for i in range(0, len(subscriptions), 1000):
        subs = subscriptions[i:i + 1000]
        skip = None
        while True:
            body = {"subscriptions": subs, "query": query, "options": {"resultFormat": "objectArray", "$top": page}}
            if skip:
                body["options"]["$skipToken"] = skip
            fd, path = tempfile.mkstemp(prefix="vmmig_arg_", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(body, f)
            try:
                res = az("rest", "--method", "post", "--url", ARG_URL, "--body", "@" + path,
                         describe="resource graph") or {}
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass
            out += res.get("data") or []
            skip = res.get("$skipToken")
            if not skip:
                break
    return out


Q_VMS = r"""Resources
| where type =~ 'microsoft.compute/virtualmachines'
| project id, name, resourceGroup, subscriptionId, location, zones, tags,
    size = tostring(properties.hardwareProfile.vmSize),
    osType = tostring(properties.storageProfile.osDisk.osType),
    osDisk = properties.storageProfile.osDisk, dataDisks = properties.storageProfile.dataDisks,
    controller = tostring(properties.storageProfile.diskControllerType),
    image = properties.storageProfile.imageReference,
    nics = properties.networkProfile.networkInterfaces,
    securityType = tostring(properties.securityProfile.securityType),
    hyperVGen = tostring(properties.extended.instanceView.hyperVGeneration),
    osName = tostring(properties.extended.instanceView.osName),
    osVersion = tostring(properties.extended.instanceView.osVersion),
    power = tostring(properties.extended.instanceView.powerState.code),
    vmss = tostring(properties.virtualMachineScaleSet.id),
    avset = tostring(properties.availabilitySet.id)"""

Q_DISKS = r"""Resources
| where type =~ 'microsoft.compute/disks' and isnotempty(managedBy)
| project id = tolower(id), name, managedBy = tolower(managedBy), sku = tostring(sku.name),
    sizeGb = toint(properties.diskSizeGB), iops = toint(properties.diskIOPSReadWrite),
    mbps = toint(properties.diskMBpsReadWrite), tier = tostring(properties.tier),
    hyperVGen = tostring(properties.hyperVGeneration), maxShares = toint(properties.maxShares),
    controllers = tostring(properties.supportedCapabilities.diskControllerTypes),
    encryption = tostring(properties.encryption.type), ade = tobool(properties.encryptionSettingsCollection.enabled),
    networkAccess = tostring(properties.networkAccessPolicy), zones,
    securityType = tostring(properties.securityProfile.securityType)"""

Q_NICS = r"""Resources
| where type =~ 'microsoft.network/networkinterfaces' and isnotempty(properties.virtualMachine.id)
| mv-expand ipc = properties.ipConfigurations
| project id = tolower(id), name, vm = tolower(tostring(properties.virtualMachine.id)),
    accel = tobool(properties.enableAcceleratedNetworking), nsg = tostring(properties.networkSecurityGroup.id),
    ipName = tostring(ipc.name), privateIp = tostring(ipc.properties.privateIPAddress),
    allocation = tostring(ipc.properties.privateIPAllocationMethod),
    subnet = tostring(ipc.properties.subnet.id), publicIp = tostring(ipc.properties.publicIPAddress.id),
    primaryIp = tobool(ipc.properties.primary)"""


def list_subscriptions(az: Az, tenant_id: str | None = None) -> list[dict]:
    subs = az.try_("account", "list", "--all", default=[]) or []
    out = []
    for s in subs:
        if tenant_id and (s.get("tenantId") or "").lower() != tenant_id.lower():
            continue
        out.append({"id": s["id"], "name": s.get("name"), "state": s.get("state"), "tenant": s.get("tenantId"),
                    "default": bool(s.get("isDefault"))})
    out.sort(key=lambda s: (s["state"] != "Enabled", (s["name"] or "").lower()))
    return out


def _short_id(rid: str | None) -> str:
    return (rid or "").rstrip("/").split("/")[-1]


def build_report(vm_recs, disk_recs, nic_recs, sub_names=None, live_by_loc=None) -> list[dict]:
    """Pure: join ARG records into one row per VM (unit-tested offline)."""
    sub_names = sub_names or {}
    live_by_loc = live_by_loc or {}
    disks = {d["id"]: d for d in disk_recs}
    nics_by_vm = {}
    for n in nic_recs:
        e = nics_by_vm.setdefault(n["vm"], {})
        nic = e.setdefault(n["id"], {"id": n["id"], "name": n["name"], "accel": bool(n.get("accel")),
                                      "nsg": _short_id(n.get("nsg")), "ips": []})
        nic["ips"].append({"name": n.get("ipName"), "private_ip": n.get("privateIp"), "allocation": n.get("allocation"),
                           "subnet": "/".join((n.get("subnet") or "").split("/")[-3::2]) if n.get("subnet") else "",
                           "public_ip": _short_id(n.get("publicIp")), "primary": bool(n.get("primaryIp"))})
    out = []
    for r in vm_recs:
        vid = r["id"].lower()
        loc = (r.get("location") or "").lower()
        size = r.get("size")
        live = live_by_loc.get((r.get("subscriptionId"), loc))
        vm = {"os_type": r.get("osType"), "hyperv_gen": r.get("hyperVGen") or None}
        rowdisks = []
        osd = r.get("osDisk") or {}
        for role, dd in [("os", osd)] + [("data", x) for x in (r.get("dataDisks") or [])]:
            md = dd.get("managedDisk") or {}
            rec = disks.get((md.get("id") or "").lower(), {})
            d = {"role": role, "lun": dd.get("lun"), "name": dd.get("name") or rec.get("name"), "id": md.get("id"),
                 "sku": rec.get("sku") or md.get("storageAccountType") or ("VHD (unmanaged)" if dd.get("vhd") else ""),
                 "size_gb": rec.get("sizeGb") or dd.get("diskSizeGB"), "iops": rec.get("iops"), "mbps": rec.get("mbps"),
                 "tier": rec.get("tier"), "caching": dd.get("caching"), "hyperv_gen": rec.get("hyperVGen"),
                 "controllers": rec.get("controllers"), "max_shares": rec.get("maxShares"),
                 "encryption": rec.get("encryption"), "ade": bool(rec.get("ade")),
                 "unmanaged": bool(dd.get("vhd")) and not md, "ephemeral": bool((dd.get("diffDiskSettings") or {}).get("option")),
                 "write_accel": bool(dd.get("writeAcceleratorEnabled")), "network_access": rec.get("networkAccess")}
            d["type"] = DISK_TYPES.get(d["sku"], d["sku"] or ("Ephemeral OS" if d["ephemeral"] else "?"))
            d.update(disk_effort(d, role, vm))
            rowdisks.append(d)
        if not vm["hyperv_gen"]:
            vm["hyperv_gen"] = rowdisks[0].get("hyperv_gen") if rowdisks else None
        imp = impact(size, loc)
        impacted = imp["codes"] != [IMPACT_NONE]
        eol = retirement(size)
        modernize = impacted or eol is not None
        disk_eff = "None"
        for d in rowdisks:
            disk_eff = _max_effort(disk_eff, d["effort"])
        vm_nics = list(nics_by_vm.get(vid, {}).values())
        if not vm_nics:
            vm_nics = [{"id": n.get("id"), "name": _short_id(n.get("id")), "accel": None, "nsg": "", "ips": []}
                       for n in (r.get("nics") or [])]
        img = r.get("image") or {}
        out.append({
            "id": r["id"], "name": r["name"], "subscription_id": r.get("subscriptionId"),
            "subscription": sub_names.get(r.get("subscriptionId"), r.get("subscriptionId")),
            "resource_group": r.get("resourceGroup"), "location": loc, "zone": (r.get("zones") or [None])[0],
            "size": size, "series": imp["series"], "generation": sizes.generation_label(size or "") if size else "?",
            "os_type": r.get("osType"), "os": " ".join(x for x in (r.get("osName"), r.get("osVersion")) if x)
            or " ".join(x for x in (img.get("offer"), img.get("sku")) if x),
            "power": (r.get("power") or "").replace("PowerState/", "") or "unknown",
            "hyperv_gen": vm["hyperv_gen"] or "?", "security_type": r.get("securityType") or "Standard",
            "controller": r.get("controller") or "SCSI", "vmss": bool(r.get("vmss")), "avset": _short_id(r.get("avset")),
            "app": ((r.get("tags") or {}).get("ST-APP-NAME") or ""),
            "impact": imp, "impacted": impacted, "eol": eol, "modernize": modernize,
            "modernize_reason": " + ".join(x for x in ("price impact" if impacted else "",
                                                        f"end of life {eol['date']}" if eol else "") if x),
            "targets": propose_targets(size, r.get("osType"), loc, live) if modernize and not r.get("vmss") else [],
            "nics": vm_nics, "disks": rowdisks, "disk_effort": disk_eff,
        })
        out[-1]["targets_note"] = targets_note(out[-1])
    out.sort(key=lambda x: (not x["modernize"], x["subscription"] or "", x["resource_group"] or "", x["name"]))
    return out


def summarize(rows: list[dict]) -> dict:
    """Counts. by_region / by_series / disk_effort cover the VMs to modernize (price impact OR end of life announced)."""
    s = {"vms": len(rows), "impacted": 0, "eol": 0, "eol_only": 0, "modernize": 0, "regional": 0, "legacy": 0, "both": 0,
         "by_region": {}, "by_series": {}, "by_power": {}, "disk_effort": {k: 0 for k in EFFORT_ORDER}}
    for r in rows:
        c = r["impact"]["codes"]
        s["impacted"] += r["impacted"]
        s["eol"] += r.get("eol") is not None
        s["eol_only"] += r.get("eol") is not None and not r["impacted"]
        s["by_power"][r.get("power") or "unknown"] = s["by_power"].get(r.get("power") or "unknown", 0) + 1
        if r.get("modernize", r["impacted"]):
            s["modernize"] += 1
            s["by_region"][r["location"]] = s["by_region"].get(r["location"], 0) + 1
            s["by_series"][r["series"] or "?"] = s["by_series"].get(r["series"] or "?", 0) + 1
            s["disk_effort"][r["disk_effort"]] += 1
        s["regional"] += IMPACT_REGIONAL in c
        s["legacy"] += IMPACT_LEGACY in c
        s["both"] += IMPACT_REGIONAL in c and IMPACT_LEGACY in c
    return s


def discover(az: Az, subscriptions: list[str], sub_names: dict | None = None, check_skus: bool = False,
             skus=None, log=None) -> dict:
    """Live discovery over the given subscription IDs."""
    log = log or az.log
    if not subscriptions:
        raise ValueError("select at least one subscription")
    log(f"discovery: querying VMs in {len(subscriptions)} subscription(s)")
    vms = arg_query(az, Q_VMS, subscriptions)
    log(f"discovery: {len(vms)} VM(s); querying disks and NICs")
    disks = arg_query(az, Q_DISKS, subscriptions) if vms else []
    nics = arg_query(az, Q_NICS, subscriptions) if vms else []
    live = {}
    if check_skus and skus is not None:
        pairs = sorted({(v["subscriptionId"], (v.get("location") or "").lower()) for v in vms
                        if impact(v.get("size"), v.get("location"))["codes"] != [IMPACT_NONE] or retirement(v.get("size"))})
        for sub, loc in pairs:
            try:
                live[(sub, loc)] = skus.region(sub, loc)
            except AzError as e:
                log(f"   SKU list failed for {loc} ({sub}): {e}")
    rows = build_report(vms, disks, nics, sub_names, live)
    return {"rows": rows, "summary": summarize(rows), "subscriptions": subscriptions, "sku_checked": bool(live),
            "source": SOURCE_2027, "eol_source": RETIREMENT_SOURCE, "regions_2027": REGION_INCREASE_2027, "excluded_2027": EXCLUDED_SERIES_2027}


def to_vmrows(rows: list[dict], only_impacted: bool = True):
    """Discovery rows -> spreadsheet.VmRow list for the assess / migrate table.

    only_impacted keeps the VMs to modernize: price impact (Feb 2027) or end of life announced."""
    from .spreadsheet import VmRow

    out = []
    for i, r in enumerate(rows, start=1):
        if only_impacted and not r.get("modernize", r["impacted"]):
            continue
        if r.get("vmss"):
            continue
        cs = sizes.get(r["size"])
        vr = VmRow(key=f"d{i}", name=r["name"], resource_group=r["resource_group"], subscription=r["subscription_id"],
                   app=r.get("app") or "", size=sizes.norm(r["size"]), original_size=sizes.norm(r["size"]),
                   location=r["location"], resource_id=r["id"], power=r.get("power") or "", os_type=r.get("os_type") or "",
                   temp_disk=("Yes - %dGB" % cs.temp_gb if cs and cs.temp_gb else ("No" if cs else "")),
                   candidates=[{"size": c["size"], "labels": [c["label"]]} for c in r["targets"]])
        out.append(vr)
    return out


CSV_HEADER = ["Subscription", "Resource group", "VM", "Region", "Size", "Series", "OS", "Power", "Gen", "Controller",
              "Impact", "Regional increase %", "Impact detail", "End of life", "Proposed targets", "NICs", "Disks", "Disk effort (max)"]


def csv_rows(rows: list[dict]):
    for r in rows:
        yield [r["subscription"], r["resource_group"], r["name"], r["location"], sizes.short(r["size"] or ""), r["series"],
               f"{r['os_type'] or ''} {r['os']}".strip(), r["power"], r["hyperv_gen"], r["controller"],
               "+".join(r["impact"]["codes"]), r["impact"]["regional_pct"] or "", r["impact"]["summary"],
               (r.get("eol") or {}).get("date") or "",
               " | ".join(f"{c['short']} ({c['label']}" + (", unavailable" if c["available"] is False else "") + ")"
                          for c in r["targets"]),
               " | ".join(f"{n['name']} " + ",".join(ip["private_ip"] or "" for ip in n["ips"])
                          + (" AccelNet" if n.get("accel") else "") for n in r["nics"]),
               " | ".join(f"{d['role']}{'' if d['lun'] is None else d['lun']}:{d['name']} {d['type']} {d['size_gb'] or '?'}GiB "
                          f"effort={d['effort']}" for d in r["disks"]),
               r["disk_effort"]]


__all__ = ["REGION_INCREASE_2027", "EXCLUDED_SERIES_2027", "series", "impact", "price_impact", "retirement", "end_of_life", "RETIREMENT_SOURCE", "is_legacy_v1v2", "propose_targets",
           "disk_effort", "build_report", "summarize", "discover", "list_subscriptions", "to_vmrows", "csv_rows",
           "CSV_HEADER"]
