"""Collect every fact needed to decide the migration path of one VM (Azure control plane + guest)."""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import sizes
from .azcli import Az, AzError

GUEST_DIR = Path(__file__).parent / "guest"


def guest_script(name: str, **repl) -> str:
    text = (GUEST_DIR / name).read_text(encoding="utf-8")
    for k, v in repl.items():
        text = text.replace(f"__{k}__", v)
    return text


class SubscriptionResolver:
    """Maps the spreadsheet subscription names (e.g. 'SharedProd') to subscription IDs."""

    def __init__(self, az: Az, tenant_id: str | None = None, overrides: dict | None = None):
        self.az, self.tenant, self.map = az, tenant_id, {}
        subs = az.try_("account", "list", "--all", default=[]) or []
        for s in subs:
            if tenant_id and s.get("tenantId", "").lower() != tenant_id.lower():
                continue
            self.map[s["name"].lower()] = s["id"]
            self.map[s["id"].lower()] = s["id"]
        for k, v in (overrides or {}).items():
            self.map[k.lower()] = v

    def resolve(self, value: str) -> str | None:
        if not value:
            return None
        v = value.strip().lower()
        if v in self.map:
            return self.map[v]
        hits = [sid for name, sid in self.map.items() if name.endswith(v) or v in name]
        return hits[0] if len(set(hits)) == 1 else None


class SkuCache:
    def __init__(self, az: Az):
        self.az, self.cache, self.family = az, {}, {}

    def region(self, sub: str, location: str) -> dict:
        key = (sub, location.lower())
        if key not in self.cache:
            self.az.log(f"loading VM SKUs for {location} (can take ~1 min, cached afterwards)")
            data = self.az.try_("vm", "list-skus", "-l", location, "--resource-type", "virtualMachines", "--all",
                                subscription=sub, default=[]) or []
            specs = {}
            for s in data:
                sp = sizes.spec_from_sku(s)
                if sp:
                    specs[sp.name] = sp
                    self.family[sp.name] = s.get("family", "")
            self.cache[key] = specs
        return self.cache[key]


def _power(iv):
    for st in (iv or {}).get("statuses", []) or []:
        if st.get("code", "").startswith("PowerState/"):
            return st["code"].split("/", 1)[1]
    return "unknown"


LOAD_DAYS = 30


def _series_points(res, field):
    out = []
    for m in (res or {}).get("value") or []:
        for ts in m.get("timeseries") or []:
            out += [p[field] for p in ts.get("data") or [] if p.get(field) is not None]
    return out


def _metric_error(e: AzError) -> str:
    msg = (e.stderr or "").strip()
    if re.search(r"AuthorizationFailed|does not have authorization|Forbidden", msg, re.I):
        return "no permission to read Azure Monitor metrics (needs Monitoring Reader or Reader on the VM)"
    if re.search(r"Failed to find metric|metric.*not (supported|found)|BadRequest", msg, re.I):
        return "metric not available for this VM"
    return "Azure Monitor query failed: " + (msg.splitlines()[-1][:200] if msg else f"rc={e.code}")


def load_metrics(az: Az, sub: str, vm_id: str, mem_gb: float | None, days: int = LOAD_DAYS) -> dict:
    """CPU / memory load of the last `days` days from Azure Monitor platform metrics (hourly grain).

    *_peak = highest hourly average (sustained load, used for sizing), *_max = highest 1-minute value,
    *_avg = mean over the period.  `reason` / `mem_reason` explain why a value is missing."""
    end = datetime.now(timezone.utc).replace(microsecond=0)
    start = end - timedelta(days=days)
    common = ["--resource", vm_id, "--interval", "PT1H", "--start-time", start.isoformat(), "--end-time", end.isoformat()]
    out = {"source": "Azure Monitor", "days": days, "cpu_peak": None, "cpu_max": None, "cpu_avg": None,
           "mem_peak": None, "mem_max": None, "mem_avg": None, "hours": 0, "reason": None, "mem_reason": None}
    try:
        cpu = az("monitor", "metrics", "list", "--metric", "Percentage CPU", "--aggregation", "Average", "Maximum", *common,
                 subscription=sub, quiet_errors=True, describe="CPU load (Azure Monitor)")
    except AzError as e:
        out["reason"] = _metric_error(e)
        return out
    avg = _series_points(cpu, "average")
    if not avg:
        out["reason"] = f"no CPU data in the last {days} days (VM deallocated during the whole period?)"
        return out
    mx = _series_points(cpu, "maximum") or avg
    out.update(hours=len(avg), cpu_peak=round(max(avg)), cpu_max=round(max(mx)), cpu_avg=round(sum(avg) / len(avg)))
    if not mem_gb:
        out["mem_reason"] = "VM memory size unknown: cannot turn the available memory into a %"
        return out
    try:
        mem = az("monitor", "metrics", "list", "--metric", "Available Memory Bytes", "--aggregation", "Average", "Minimum", *common,
                 subscription=sub, quiet_errors=True, describe="memory load (Azure Monitor)")
    except AzError as e:
        out["mem_reason"] = _metric_error(e)
        return out
    free = _series_points(mem, "average")
    if not free:
        out["mem_reason"] = "no 'Available Memory Bytes' data (metric not emitted for this VM / OS)"
        return out
    total = mem_gb * 1024 ** 3
    used = lambda b: max(0, min(100, round(100 - 100 * b / total)))
    low = _series_points(mem, "minimum") or free
    out.update(mem_peak=used(min(free)), mem_max=used(min(low)), mem_avg=used(sum(free) / len(free)))
    return out


def collect(az: Az, sub: str, rg: str, name: str, skus: SkuCache, target: str | None = None,
            run_guest: bool = True, metrics: bool = True) -> dict:
    f: dict = {"name": name, "resource_group": rg, "subscription_id": sub, "errors": []}
    vm = az("vm", "show", "-g", rg, "-n", name, subscription=sub)
    iv = az.try_("vm", "get-instance-view", "-g", rg, "-n", name, "--query", "instanceView", subscription=sub) or {}
    f["vm_json"] = vm
    sp = vm.get("storageProfile", {})
    osd = sp.get("osDisk", {}) or {}
    hw = vm.get("hardwareProfile", {}) or {}
    sec = vm.get("securityProfile") or {}
    f.update({
        "id": vm["id"], "location": vm["location"], "size": hw.get("vmSize"),
        "os_type": osd.get("osType"), "zone": (vm.get("zones") or [None])[0],
        "avset_id": (vm.get("availabilitySet") or {}).get("id"),
        "ppg_id": (vm.get("proximityPlacementGroup") or {}).get("id"),
        "vmss_id": (vm.get("virtualMachineScaleSet") or {}).get("id"),
        "host_id": (vm.get("host") or {}).get("id") or (vm.get("hostGroup") or {}).get("id"),
        "priority": vm.get("priority") or "Regular",
        "license_type": vm.get("licenseType"),
        "security_type": sec.get("securityType") or "Standard",
        "encryption_at_host": bool(sec.get("encryptionAtHost")),
        "controller": sp.get("diskControllerType") or "SCSI",
        "image": sp.get("imageReference") or {},
        "ephemeral_os": bool((osd.get("diffDiskSettings") or {}).get("option")),
        "identity": vm.get("identity"),
        "tags": vm.get("tags") or {},
        "boot_diag": (vm.get("diagnosticsProfile") or {}).get("bootDiagnostics") or {},
        "ultra_ssd": bool((vm.get("additionalCapabilities") or {}).get("ultraSsdEnabled")),
        "hibernation": bool((vm.get("additionalCapabilities") or {}).get("hibernationEnabled")),
        "capacity_reservation": bool(vm.get("capacityReservation")),
        "power_state": _power(iv),
        "os_name": iv.get("osName"), "os_version": iv.get("osVersion"),
        "hyperv_gen": iv.get("hyperVGeneration"),
        "agent_status": ((iv.get("vmAgent") or {}).get("statuses") or [{}])[0].get("displayStatus"),
    })
    # OS disk + data disks
    od = az.try_("disk", "show", "--ids", osd.get("managedDisk", {}).get("id", ""), subscription=sub) if osd.get(
        "managedDisk") else None
    f["os_disk"] = {
        "id": (od or {}).get("id") or (osd.get("managedDisk") or {}).get("id"), "name": osd.get("name"),
        "sku": ((od or {}).get("sku") or {}).get("name"), "size_gb": (od or {}).get("diskSizeGB"),
        "delete_option": osd.get("deleteOption") or "Detach", "caching": osd.get("caching"),
        "hyperv_gen": (od or {}).get("hyperVGeneration"), "zone": ((od or {}).get("zones") or [None])[0],
        "controllers": ((od or {}).get("supportedCapabilities") or {}).get("diskControllerTypes"),
        "encryption": ((od or {}).get("encryptionSettingsCollection") or {}).get("enabled"),
        "managed": bool(osd.get("managedDisk")), "network_access": (od or {}).get("networkAccessPolicy"),
        "disk_access_id": (od or {}).get("diskAccessId"),
        "security_type": ((od or {}).get("securityProfile") or {}).get("securityType"),
    }
    f["hyperv_gen"] = f["hyperv_gen"] or f["os_disk"]["hyperv_gen"] or "V1"
    f["data_disks"] = []
    for d in sp.get("dataDisks", []) or []:
        md = d.get("managedDisk") or {}
        dd = az.try_("disk", "show", "--ids", md.get("id", ""), subscription=sub) if md.get("id") else None
        f["data_disks"].append({
            "id": md.get("id"), "name": d.get("name"), "lun": d.get("lun"), "caching": d.get("caching"),
            "sku": ((dd or {}).get("sku") or {}).get("name") or md.get("storageAccountType"),
            "size_gb": (dd or {}).get("diskSizeGB") or d.get("diskSizeGb"),
            "delete_option": d.get("deleteOption") or "Detach", "write_accel": bool(d.get("writeAcceleratorEnabled")),
            "shared": ((dd or {}).get("maxShares") or 1) > 1, "managed": bool(md.get("id")),
            "zone": ((dd or {}).get("zones") or [None])[0],
        })
    # NICs
    f["nics"] = []
    for n in (vm.get("networkProfile") or {}).get("networkInterfaces", []) or []:
        nj = az.try_("network", "nic", "show", "--ids", n["id"], subscription=sub) or {}
        f["nics"].append({"id": n["id"], "name": nj.get("name") or n["id"].split("/")[-1],
                          "primary": bool(n.get("primary", True)), "delete_option": n.get("deleteOption") or "Detach",
                          "accel": bool(nj.get("enableAcceleratedNetworking"))})
    # Extensions
    exts = az.try_("vm", "extension", "list", "-g", rg, "--vm-name", name, subscription=sub, default=[]) or []
    f["extensions"] = [{"name": e.get("name"), "publisher": e.get("publisher"),
                        "type": e.get("typePropertiesType") or e.get("type_properties_type") or e.get("type"),
                        "version": e.get("typeHandlerVersion")} for e in exts]
    ext_types = " ".join(f"{e['publisher']}.{e['type']}".lower() for e in f["extensions"])
    f["ade"] = "azurediskencryption" in ext_types or bool(f["os_disk"].get("encryption"))
    f["asr"] = "siterecovery" in ext_types or "recoveryservices.siterecovery" in ext_types
    f["mde"] = "mde.windows" in ext_types or "mde.linux" in ext_types
    # Azure Backup
    f["backup"] = {"protected": False}
    vault = az.try_("backup", "protection", "check-vm", "--vm", vm["id"], subscription=sub, parse=False, default="")
    if vault and vault.strip():
        vid = vault.strip().strip('"')
        vrg = re.search(r"/resourceGroups/([^/]+)/", vid, re.I)
        vname = vid.rstrip("/").split("/")[-1]
        f["backup"] = {"protected": True, "vault_id": vid, "policy": None, "policy_type": "unknown"}
        if vrg:
            items = az.try_("backup", "item", "list", "-g", vrg.group(1), "-v", vname, "--backup-management-type",
                            "AzureIaasVM", "--workload-type", "VM", subscription=sub, default=[]) or []
            for it in items:
                pr = it.get("properties") or {}
                if (pr.get("sourceResourceId") or pr.get("virtualMachineId") or "").lower() == vm["id"].lower():
                    pol = (pr.get("policyName") or (pr.get("policyId") or "").split("/")[-1]) or None
                    f["backup"]["policy"] = pol
                    if pol:
                        pj = az.try_("backup", "policy", "show", "-g", vrg.group(1), "-v", vname, "-n", pol,
                                     subscription=sub) or {}
                        ptype = (pj.get("properties") or {}).get("policyType")
                        f["backup"]["policy_type"] = "Enhanced" if ptype == "V2" else ("Standard" if ptype else "unknown")
    # Locks (subscription, RG or the VM itself)
    locks = az.try_("lock", "list", subscription=sub, default=[]) or []
    rel = []
    for lk in locks:
        lid = (lk.get("id") or "").lower()
        scope = lid.split("/providers/microsoft.authorization/locks/")[0]
        if scope in (f"/subscriptions/{sub}".lower(), f"/subscriptions/{sub}/resourcegroups/{rg}".lower(),
                     vm["id"].lower()) or (f["os_disk"]["id"] or "#").lower() == scope or \
                any((d["id"] or "#").lower() == scope for d in f["data_disks"]) or \
                any(n["id"].lower() == scope for n in f["nics"]):
            rel.append({"level": lk.get("level"), "name": lk.get("name"), "scope": scope})
    f["locks"] = rel
    # SKUs (current, target, region)
    reg = skus.region(sub, f["location"])
    f["sku_live"] = bool(reg)
    f["region_specs"] = reg
    f["current_spec"] = reg.get(f["size"]) or sizes.get(f["size"])
    if metrics:
        cs = f["current_spec"]
        mem = cs.get("mem_gb") if isinstance(cs, dict) else getattr(cs, "mem_gb", None)
        f["load"] = load_metrics(az, sub, vm["id"], mem)
    if target:
        fam = skus.family.get(sizes.norm(target))
        if fam:
            usage = az.try_("vm", "list-usage", "-l", f["location"], subscription=sub, default=[]) or []
            for u in usage:
                if (u.get("name") or {}).get("value", "").lower() == fam.lower():
                    f["quota"] = {"family": fam, "current": int(u.get("currentValue", 0)), "limit": int(u.get("limit", 0))}
                    break
    # Guest checks
    f["guest"] = None
    if run_guest and f["power_state"] == "running" and not f["vmss_id"]:
        win = (f["os_type"] or "").lower() == "windows"
        try:
            f["guest"] = az.run_command(rg, name, guest_script("win_assess.ps1" if win else "linux_assess.sh"),
                                        windows=win, subscription=sub, describe="guest assessment (read-only)",
                                        timeout=900)
        except AzError as e:
            f["errors"].append(f"guest assessment failed: {e}")
    elif f["power_state"] != "running":
        f["errors"].append(f"VM is {f['power_state']} - in-guest checks skipped (start it and re-run the assessment)")
    return f


def resolve_vm(az: Az, resolver: SubscriptionResolver, row, rg_override: str | None = None) -> tuple:
    """Return (subscription_id, resource_group) for a spreadsheet row, searching by name if needed."""
    rid = getattr(row, "resource_id", "") or ""
    m = re.match(r"^/subscriptions/([^/]+)/resourceGroups/([^/]+)/", rid, re.I)
    if m:
        return m.group(1), m.group(2)
    sub = resolver.resolve(row.subscription) if row.subscription else None
    rg = rg_override or row.resource_group
    if sub and rg:
        return sub, rg
    q = f"Resources | where type =~ 'microsoft.compute/virtualmachines' and name =~ '{row.name}' | project subscriptionId, resourceGroup"
    res = az.try_("graph", "query", "-q", q, "--first", "5", default={}) or {}
    data = res.get("data") or []
    if len(data) == 1:
        return data[0]["subscriptionId"], data[0]["resourceGroup"]
    raise LookupError(f"cannot resolve subscription/resource group for {row.name} (subscription '{row.subscription}')")


def facts_offline(row) -> dict:
    """Facts built from the spreadsheet only (no Azure call) - gives a PROVISIONAL verdict."""
    r = row if isinstance(row, dict) else row.to_dict()
    size = r.get("size")
    win = None
    n = (r.get("name") or "").lower()
    if re.match(r"^azu.w", n) or re.match(r"^azu..w", n):
        win = "Windows"
    elif re.match(r"^azu.l", n):
        win = "Linux"
    temp = bool(re.search(r"yes", r.get("temp_disk") or "", re.I))
    spec = sizes.get(size)
    return {
        "name": r.get("name"), "resource_group": r.get("resource_group"), "subscription_id": r.get("subscription"),
        "location": r.get("location"), "size": size, "os_type": win, "hyperv_gen": "V1", "security_type": "Standard",
        "controller": "SCSI", "current_spec": spec, "nics": [], "data_disks": [], "os_disk": {"managed": True},
        "guest": None, "offline": True, "temp_hint": temp,
        "load": {"reason": "offline preview: the live assessment reads the CPU / memory load from Azure Monitor"},
        "errors": ["offline preview: Azure and in-guest checks not run (OS type guessed from the VM name, Gen1 assumed)"],
    }


def env_info() -> dict:
    return {"cwd": os.getcwd()}
