"""Backup (config export + verified incremental snapshots), rollback plan, migration executor and rollback.

Every mutating action goes through Az(mutating=True) so DRY-RUN prints the exact command instead.
State is persisted per VM in <workdir>/<vm>/state.json so a failed run can be rolled back or resumed.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import time
from datetime import datetime, timezone
from pathlib import Path

from . import rules, sizes, warning
from .azcli import Az, AzError
from .collect import SkuCache, collect, guest_script

SAFE_STEPS_FOR_RESIZE_BACK = {"precheck", "export", "snapshot", "restore_point", "detach_options", "guest_win_a", "restart",
                              "guest_linux", "deallocate", "resize_staging", "resize", "start", "post_check",
                              "restore_options"}


def ts():
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


class StepFailed(RuntimeError):
    pass


def vm_dir(workdir, sub, rg, name) -> Path:
    p = Path(workdir) / sub / rg.lower() / name
    p.mkdir(parents=True, exist_ok=True)
    return p


def _save(p: Path, obj):
    p.write_text(json.dumps(obj, indent=2, default=lambda o: getattr(o, "__dict__", str(o))), encoding="utf-8")


def _load(p: Path, default=None):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def public_facts(f: dict) -> dict:
    return {k: v for k, v in f.items() if k not in ("region_specs",)}


# --------------------------------------------------------------------------- VM (re)creation
def create_args(vm_json: dict, name: str, rg: str, os_disk_id: str, size: str, security: str, secure_boot=True,
                nvme=False) -> list:
    """`az vm create` arguments that rebuild a VM around an existing OS disk and NICs."""
    sp = vm_json.get("storageProfile", {})
    os_type = (sp.get("osDisk") or {}).get("osType", "Linux")
    nics = sorted((vm_json.get("networkProfile") or {}).get("networkInterfaces") or [], key=lambda n: not n.get("primary", False))
    a = ["vm", "create", "-g", rg, "-n", name, "--attach-os-disk", os_disk_id, "--os-type", os_type,
         "--size", size, "--location", vm_json["location"], "--nics"] + [n["id"] for n in nics]
    if vm_json.get("zones"):
        a += ["--zone", vm_json["zones"][0]]
    if (vm_json.get("availabilitySet") or {}).get("id"):
        a += ["--availability-set", vm_json["availabilitySet"]["id"]]
    if (vm_json.get("proximityPlacementGroup") or {}).get("id"):
        a += ["--ppg", vm_json["proximityPlacementGroup"]["id"]]
    if vm_json.get("licenseType"):
        a += ["--license-type", vm_json["licenseType"]]
    if security == "TrustedLaunch":
        a += ["--security-type", "TrustedLaunch", "--enable-secure-boot", str(bool(secure_boot)).lower(), "--enable-vtpm", "true"]
    else:
        a += ["--security-type", "Standard"]
    if nvme:
        a += ["--disk-controller-type", "NVMe"]
    if (vm_json.get("securityProfile") or {}).get("encryptionAtHost"):
        a += ["--encryption-at-host", "true"]
    tags = vm_json.get("tags") or {}
    if tags:
        a += ["--tags"] + [f"{k}={v}" for k, v in tags.items()]
    ident = vm_json.get("identity") or {}
    ids = []
    if "SystemAssigned" in (ident.get("type") or ""):
        ids.append("[system]")
    ids += list((ident.get("userAssignedIdentities") or {}).keys())
    if ids:
        a += ["--assign-identity"] + ids
    return a


def data_disk_attach_args(rg, name, d) -> list:
    a = ["vm", "disk", "attach", "-g", rg, "--vm-name", name, "--name", d["managedDisk"]["id"] if "managedDisk" in d else d["id"],
         "--lun", str(d["lun"])]
    if d.get("caching"):
        a += ["--caching", d["caching"]]
    return a


# --------------------------------------------------------------------------- rollback plan (human + script)
def write_rollback_plan(d: Path, vm_json: dict, snaps: dict, sub: str, a: dict):
    name, rg = vm_json["name"], vm_json["id"].split("/")[4]
    sp = vm_json["storageProfile"]
    osd = sp["osDisk"]
    orig_size = vm_json["hardwareProfile"]["vmSize"]
    sec = (vm_json.get("securityProfile") or {}).get("securityType") or "Standard"
    stamp = snaps.get("stamp", "TS")
    os_snap = (snaps.get("os") or {}).get("id", "<OS-SNAPSHOT-ID>")
    sku = (snaps.get("os") or {}).get("disk_sku") or "Premium_LRS"
    new_os = f"{osd['name']}-rb-{stamp}"[:80]
    zone = (vm_json.get("zones") or [None])[0]
    lines = ["#!/bin/bash", "# " + "=" * 98,
             f"# {warning.WARNING_TITLE}", *[f"# {l}" for l in re.findall(r".{1,96}(?:\s|$)", warning.WARNING_TEXT)],
             "# " + "=" * 98,
             f"# ROLLBACK for VM {name} (resource group {rg}, subscription {sub})",
             f"# Original size {orig_size}, security type {sec}, controller {sp.get('diskControllerType') or 'SCSI'}",
             f"# Target was {a.get('target')} via path '{a.get('path')}'",
             "# Option A (only if NO Trusted Launch / NVMe / MBR2GPT / rebuild step was done): resize back",
             "# Option B (always works): recreate the VM from the OS-disk snapshot, keep current data disks and NICs",
             "set -euo pipefail",
             f"SUB={sub}; RG={rg}; VM={name}",
             'read -r -p "Type I UNDERSTAND to run the rollback of $VM: " OK; [ "$OK" = "I UNDERSTAND" ] || exit 1',
             'MODE=${1:-B}',
             'if [ "$MODE" = A ]; then',
             '  az vm deallocate --subscription $SUB -g $RG -n $VM',
             f'  az vm update --subscription $SUB -g $RG -n $VM --set hardwareProfile.vmSize={orig_size} storageProfile.diskControllerType=SCSI',
             '  az vm start --subscription $SUB -g $RG -n $VM; exit 0', 'fi',
             "# --- Option B",
             f"az disk create --subscription $SUB -g $RG -n {new_os} --source {os_snap} --sku {sku} --location {vm_json['location']}"
             + (f" --zone {zone}" if zone else "") + (" --hyper-v-generation V1" if sec == "Standard" and (osd.get('osType') and True) and snaps.get('os_gen') == 'V1' else ""),
             "# keep disks and NICs when deleting the VM object",
             "az vm update --subscription $SUB -g $RG -n $VM --set storageProfile.osDisk.deleteOption=Detach "
             + " ".join(f"storageProfile.dataDisks[{i}].deleteOption=Detach" for i, _ in enumerate(sp.get("dataDisks") or []))
             + " " + " ".join(f"networkProfile.networkInterfaces[{i}].deleteOption=Detach" for i, _ in enumerate((vm_json.get('networkProfile') or {}).get('networkInterfaces') or [])) + " || true",
             "az vm delete --subscription $SUB -g $RG -n $VM --yes",
             "az " + " ".join(shlex.quote(x) for x in create_args(vm_json, name, rg, f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Compute/disks/{new_os}", orig_size, sec)) + " --subscription $SUB",
             ]
    for dd in sp.get("dataDisks") or []:
        lines.append("az " + " ".join(shlex.quote(x) for x in data_disk_attach_args(rg, name, dd)) + " --subscription $SUB")
    bd = (vm_json.get("diagnosticsProfile") or {}).get("bootDiagnostics") or {}
    if bd.get("enabled"):
        uri = bd.get("storageUri")
        lines.append("az vm boot-diagnostics enable --subscription $SUB -g $RG -n $VM" + (f" --storage {uri}" if uri else ""))
    lines += ["# Re-deploy the VM extensions listed in extensions.json (Policy / your automation) and re-check Azure Backup.",
              f"# Data-disk snapshots (if you also need to roll back data): {json.dumps([s.get('id') for s in snaps.get('data', [])])}"]
    (d / "rollback.sh").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    md = [f"# Rollback plan - {name}", "", f"**{warning.WARNING_TITLE}** - {warning.WARNING_TEXT}", "",
          f"* Original: `{orig_size}`, security `{sec}`, generation `{snaps.get('os_gen')}`, controller `{sp.get('diskControllerType') or 'SCSI'}`",
          f"* Target: `{a.get('target')}`, path `{a.get('path')}`",
          f"* OS snapshot: `{os_snap}`",
          *[f"* Data snapshot LUN {s.get('lun')}: `{s.get('id')}`" for s in snaps.get("data", [])],
          "", "## Automatic", "`python vmmig_cli.py rollback --vm-dir <this folder>` (chooses A or B from state.json)",
          "", "## Manual", "See `rollback.sh` (Option A = resize back, Option B = recreate from snapshot).",
          "", "Notes: Trusted Launch, MBR2GPT and the NVMe switch cannot be undone in place - Option B is required after them. "
          "Data disks are re-attached as they are now (no data loss); use the data snapshots only if the data itself must be restored."]
    (d / "ROLLBACK.md").write_text("\n".join(md) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- executor
class Migrator:
    def __init__(self, az: Az, workdir: str, snapshot_rg: str | None = None, snapshot_sku: str = "Standard_LRS",
                 restore_point: bool = False, agent_timeout: int = 900):
        self.az, self.workdir = az, workdir
        self.snapshot_rg, self.snapshot_sku = snapshot_rg, snapshot_sku
        self.restore_point, self.agent_timeout = restore_point, agent_timeout
        self.skus = SkuCache(az)

    # ---- helpers
    def wait_agent(self, sub, rg, name, timeout=None):
        if self.az.dry_run:
            return True
        t0 = time.time()
        timeout = timeout or self.agent_timeout
        while time.time() - t0 < timeout:
            iv = self.az.try_("vm", "get-instance-view", "-g", rg, "-n", name, "--query", "instanceView", subscription=sub) or {}
            st = ((iv.get("vmAgent") or {}).get("statuses") or [{}])[0].get("displayStatus")
            pw = [s["code"] for s in iv.get("statuses", []) if s.get("code", "").startswith("PowerState/")]
            if st == "Ready" and pw and pw[0] == "PowerState/running":
                self.az.log(f"   {name}: VM agent Ready after {int(time.time() - t0)}s")
                return True
            self.az.log(f"   ... {name}: waiting for the VM agent ({st or 'no status'}, {int(time.time() - t0)}s)")
            time.sleep(20)
        return False

    def _snapshot(self, sub, rg_snap, disk: dict, label: str, location: str, stamp: str, vm: str) -> dict:
        existing = self.az.try_("snapshot", "list", "--query",
                                f"[?creationData.sourceResourceId=='{disk['id']}' && incremental].sku.name",
                                subscription=sub, default=[]) or []
        sku = existing[0] if existing else self.snapshot_sku
        name = re.sub(r"[^A-Za-z0-9_.-]", "-", f"vmmig-{vm}-{label}-{stamp}")[:80]
        self.az("snapshot", "create", "-g", rg_snap, "-n", name, "--source", disk["id"], "--incremental", "true",
                "--sku", sku, "--location", location, "--tags", f"vmmig-vm={vm}", f"vmmig-disk={disk.get('name')}",
                f"vmmig-run={stamp}", subscription=sub, mutating=True, describe=f"snapshot {label}")
        sid = f"/subscriptions/{sub}/resourceGroups/{rg_snap}/providers/Microsoft.Compute/snapshots/{name}"
        if not self.az.dry_run:
            t0 = time.time()
            while True:
                s = self.az("snapshot", "show", "--ids", sid, "--query",
                            "{p:completionPercent,s:provisioningState}", subscription=sub) or {}
                if s.get("s") == "Succeeded" and (s.get("p") in (None, 100, 100.0)):
                    break
                if time.time() - t0 > 7200:
                    raise StepFailed(f"snapshot {name} not complete after 2h")
                self.az.log(f"   ... snapshot {name}: {s.get('p')}%")
                time.sleep(20)
        return {"id": sid, "name": name, "sku": sku, "disk_id": disk["id"], "disk_sku": disk.get("sku"),
                "lun": disk.get("lun"), "label": label}

    # ---- main
    def migrate(self, row: dict, sub: str, rg: str, name: str, target: str, assessment: dict | None = None,
                ask=lambda q: True) -> dict:
        d = vm_dir(self.workdir, sub, rg, name)
        st = _load(d / "state.json", {}) or {}
        if st.get("status") in ("running", "failed") and st.get("done"):
            raise StepFailed(f"{name}: a previous run is '{st['status']}' (steps done: {st['done']}). "
                             f"Roll back first (vmmig_cli.py rollback --vm-dir {d}) or delete state.json after checking.")
        st = {"vm": name, "rg": rg, "sub": sub, "target": target, "started": ts(), "status": "running", "done": [],
              "dry_run": self.az.dry_run}
        self.az.log_file = str(d / "migration.log")

        def mark(step):
            st["done"].append(step)
            if not self.az.dry_run:
                _save(d / "state.json", st)
            self.az.log(f"== {name}: step '{step}' OK")

        try:
            # precheck: fresh facts + fresh verdict must be GO
            f = collect(self.az, sub, rg, name, self.skus, target=target, run_guest=True, metrics=False)
            a = rules.decide(f, target, row)
            _save(d / "assessment.json", a)
            if a["status"] != rules.GO:
                raise StepFailed(f"assessment is {a['status']}: " + "; ".join(i["message"] for i in a["blockers"] + a["actions"] + a["incomplete"]))
            if assessment and assessment.get("path") != a["path"]:
                self.az.log(f"   note: path changed since the earlier assessment ({assessment.get('path')} -> {a['path']})")
            plan = [s["id"] for s in a["plan"]]
            fl = a["flags"]
            win = fl.get("win")
            mark("precheck")
            vmj = f["vm_json"]
            loc = f["location"]

            # export + snapshots + rollback plan
            _save(d / "vm.json", vmj)
            _save(d / "facts.json", public_facts(f))
            _save(d / "extensions.json", f.get("extensions"))
            mark("export")
            stamp = ts()
            rg_snap = self.snapshot_rg or rg
            snaps = {"stamp": stamp, "os_gen": f.get("hyperv_gen"), "os": None, "data": []}
            snaps["os"] = self._snapshot(sub, rg_snap, f["os_disk"], "os", loc, stamp, name)
            for dd in f["data_disks"]:
                snaps["data"].append(self._snapshot(sub, rg_snap, dd, f"lun{dd['lun']}", loc, stamp, name))
            _save(d / "snapshots.json", snaps)
            write_rollback_plan(d, vmj, snaps, sub, a)
            mark("snapshot")
            if self.restore_point and "restore_point" in plan:
                try:
                    self.az("restore-point", "collection", "create", "-g", rg, "--collection-name", f"vmmig-rpc-{name}",
                            "--source-id", vmj["id"], "--location", loc, subscription=sub, mutating=True)
                    self.az("restore-point", "create", "-g", rg, "--collection-name", f"vmmig-rpc-{name}", "-n",
                            f"vmmig-{stamp}", subscription=sub, mutating=True, timeout=3600)
                    mark("restore_point")
                except AzError as e:
                    self.az.log(f"   restore point skipped (non-blocking): {e}")

            # deleteOption=Detach everywhere (needed for rebuild and for a later rollback)
            sets = []
            if (f["os_disk"].get("delete_option") or "Detach") != "Detach":
                sets.append("storageProfile.osDisk.deleteOption=Detach")
            for i, dd in enumerate(f["data_disks"]):
                if (dd.get("delete_option") or "Detach") != "Detach":
                    sets.append(f"storageProfile.dataDisks[{i}].deleteOption=Detach")
            for i, n in enumerate(f["nics"]):
                if (n.get("delete_option") or "Detach") != "Detach":
                    sets.append(f"networkProfile.networkInterfaces[{i}].deleteOption=Detach")
            if sets:
                self.az("vm", "update", "-g", rg, "-n", name, "--set", *sets, subscription=sub, mutating=True,
                        describe="deleteOption=Detach")
            mark("detach_options")

            if not ask(f"{name}: backups done (snapshots {snaps['os'] and snaps['os']['name']}). Start the guest preparation / downtime now?"):
                raise StepFailed("stopped by the operator before any guest change (backups kept)")

            # guest preparation
            if "guest_win_a" in plan:
                res = self.az.run_command(rg, name, guest_script(
                    "win_prep_a.ps1", SET_STORNVME="$true" if fl.get("needs_nvme") else "$false",
                    MOVE_PAGEFILE="$true", DISABLE_HIBERNATE="$true" if fl.get("needs_gen2") else "$false"),
                    windows=True, subscription=sub, mutating=True, describe="guest prep A")
                if res is not None and not res.get("ok"):
                    raise StepFailed(f"guest prep A failed: {res}")
                self.az.log(f"   guest prep A: {res}")
                mark("guest_win_a")
                self.az("vm", "restart", "-g", rg, "-n", name, subscription=sub, mutating=True, parse=False, describe="restart")
                if not self.wait_agent(sub, rg, name):
                    raise StepFailed("VM agent not Ready after restart")
                mark("restart")
            if "guest_win_b" in plan:
                res = self.az.run_command(rg, name, guest_script("win_prep_b.ps1", REQUIRE_PAGEFILE_OFF_D="$true"),
                                          windows=True, subscription=sub, mutating=True, describe="MBR2GPT")
                self.az.log(f"   MBR2GPT: {res}")
                if res is not None and not res.get("ok"):
                    raise StepFailed(f"MBR2GPT failed, the VM is unchanged (still Gen1 / MBR): {res}")
                mark("guest_win_b")
            if "guest_linux" in plan:
                res = self.az.run_command(rg, name, guest_script("linux_prep.sh"), windows=False, subscription=sub,
                                          mutating=True, describe="Linux NVMe prep")
                self.az.log(f"   Linux prep: {res}")
                if res is not None and res.get("nvme_ready") != "YES":
                    raise StepFailed(f"guest NOT NVMe-ready - VM not deallocated, still bootable on SCSI: {res}")
                mark("guest_linux")

            # control-plane changes
            self.az("vm", "deallocate", "-g", rg, "-n", name, subscription=sub, mutating=True, parse=False, describe="deallocate")
            mark("deallocate")
            if fl.get("staging"):
                self.az("vm", "update", "-g", rg, "-n", name, "--set", f"hardwareProfile.vmSize={fl['staging']}",
                        subscription=sub, mutating=True, describe="resize to staging size")
                mark("resize_staging")
            if "trusted_launch" in plan:
                self.az("vm", "update", "-g", rg, "-n", name, "--security-type", "TrustedLaunch", "--enable-secure-boot",
                        str(bool(fl.get("secure_boot", True))).lower(), "--enable-vtpm", "true", subscription=sub,
                        mutating=True, describe="Trusted Launch (Gen2)")
                mark("trusted_launch")
            if "tag_nvme" in plan:
                self.az("disk", "update", "--ids", f["os_disk"]["id"], "--set",
                        "supportedCapabilities.diskControllerTypes=SCSI, NVMe", subscription=sub, mutating=True,
                        describe="tag OS disk NVMe-capable")
                mark("tag_nvme")
            if "rebuild" in plan:
                self._rebuild(sub, rg, name, vmj, target, fl, f)
                mark("rebuild")
            elif "resize_nvme" in plan:
                self.az("vm", "update", "-g", rg, "-n", name, "--set", f"hardwareProfile.vmSize={target}",
                        "storageProfile.diskControllerType=NVMe", subscription=sub, mutating=True, describe="resize + NVMe")
                mark("resize_nvme")
            else:
                self.az("vm", "update", "-g", rg, "-n", name, "--set", f"hardwareProfile.vmSize={target}",
                        subscription=sub, mutating=True, describe="resize")
                mark("resize")
            self.az("vm", "start", "-g", rg, "-n", name, subscription=sub, mutating=True, parse=False, describe="start")
            if not self.wait_agent(sub, rg, name):
                raise StepFailed("VM agent not Ready after start (check boot diagnostics / serial console)")
            mark("start")
            post = None
            if not self.az.dry_run:
                post = self.az.run_command(rg, name, guest_script("win_post.ps1" if win else "linux_post.sh"),
                                           windows=win, subscription=sub, describe="post-check (read-only)")
                self.az.log(f"   post-check: {post}")
                if post and str(post.get("ok")).lower() in ("false", "no"):
                    st["post_check_warning"] = post
            mark("post_check")
            # restore delete options
            orig = {"os": f["os_disk"].get("delete_option"), "data": [x.get("delete_option") for x in f["data_disks"]],
                    "nics": [n.get("delete_option") for n in f["nics"]]}
            sets = []
            if orig["os"] and orig["os"] != "Detach":
                sets.append(f"storageProfile.osDisk.deleteOption={orig['os']}")
            for i, o in enumerate(orig["data"]):
                if o and o != "Detach":
                    sets.append(f"storageProfile.dataDisks[{i}].deleteOption={o}")
            for i, o in enumerate(orig["nics"]):
                if o and o != "Detach":
                    sets.append(f"networkProfile.networkInterfaces[{i}].deleteOption={o}")
            if sets:
                self.az("vm", "update", "-g", rg, "-n", name, "--set", *sets, subscription=sub, mutating=True,
                        describe="restore deleteOption")
            mark("restore_options")
            st["status"] = "dry-run" if self.az.dry_run else "done"
            st["post"] = post
            st["finished"] = ts()
        except (StepFailed, AzError) as e:
            st["status"] = "failed"
            st["error"] = str(e)
            self.az.log(f"!! {name}: FAILED - {e}")
            safe = set(st["done"]) <= SAFE_STEPS_FOR_RESIZE_BACK
            st["rollback_hint"] = (
                "Nothing was changed (no step completed) - fix the cause and run the migration again." if not st["done"]
                else "Nothing irreversible was done; snapshots are kept." if set(st["done"]) <= {"precheck", "export", "snapshot", "restore_point", "detach_options"}
                else ("Rollback option A (resize back) is enough." if safe else
                      "Rollback option B (recreate from the OS snapshot) is required."))
        finally:
            if not self.az.dry_run:
                _save(d / "state.json", st)
        st["dir"] = str(d)
        return st

    def _rebuild(self, sub, rg, name, vmj, target, fl, f):
        cur = self.az("vm", "show", "-g", rg, "-n", name, subscription=sub) if not self.az.dry_run else vmj
        sec = (cur.get("securityProfile") or {}).get("securityType") or "Standard"
        sb = ((cur.get("securityProfile") or {}).get("uefiSettings") or {}).get("secureBootEnabled", True)
        self.az("vm", "delete", "-g", rg, "-n", name, "--yes", subscription=sub, mutating=True, parse=False,
                describe="delete VM object (disks + NICs kept)")
        args = create_args(cur, name, rg, f["os_disk"]["id"], target, sec if sec != "Standard" or not fl.get("needs_gen2") else "TrustedLaunch",
                           secure_boot=sb, nvme=fl.get("needs_nvme"))
        self.az(*args, subscription=sub, mutating=True, describe="recreate VM", timeout=3600)
        for dd in sorted(cur["storageProfile"].get("dataDisks") or [], key=lambda x: x["lun"]):
            self.az(*data_disk_attach_args(rg, name, dd), subscription=sub, mutating=True, describe=f"attach LUN {dd['lun']}")
        bd = (cur.get("diagnosticsProfile") or {}).get("bootDiagnostics") or {}
        if bd.get("enabled"):
            extra = ["--storage", bd["storageUri"]] if bd.get("storageUri") else []
            self.az("vm", "boot-diagnostics", "enable", "-g", rg, "-n", name, *extra, subscription=sub, mutating=True,
                    parse=False, describe="boot diagnostics")


# --------------------------------------------------------------------------- rollback
def rollback(az: Az, vmdir: str, mode: str = "auto", restore_data_from_snapshots: bool = False) -> dict:
    d = Path(vmdir)
    st = _load(d / "state.json", {}) or {}
    vmj = _load(d / "vm.json")
    snaps = _load(d / "snapshots.json")
    if not vmj or not snaps:
        raise StepFailed(f"{d}: vm.json / snapshots.json missing - nothing to roll back from")
    sub, rg, name = vmj["id"].split("/")[2], vmj["id"].split("/")[4], vmj["name"]
    az.log_file = str(d / "rollback.log")
    done = set(st.get("done") or [])
    if mode == "auto":
        mode = "A" if done <= SAFE_STEPS_FOR_RESIZE_BACK else "B"
    orig_size = vmj["hardwareProfile"]["vmSize"]
    sec = (vmj.get("securityProfile") or {}).get("securityType") or "Standard"
    az.log(f"== rollback {name}: mode {mode} (steps done: {sorted(done)})")
    exists = az.try_("vm", "show", "-g", rg, "-n", name, subscription=sub)
    if mode == "A":
        if exists:
            az("vm", "deallocate", "-g", rg, "-n", name, subscription=sub, mutating=True, parse=False)
            az("vm", "update", "-g", rg, "-n", name, "--set", f"hardwareProfile.vmSize={orig_size}",
               subscription=sub, mutating=True, describe="resize back")
            az("vm", "start", "-g", rg, "-n", name, subscription=sub, mutating=True, parse=False)
        else:
            mode = "B"
    if mode == "B":
        stamp = ts()
        osd = vmj["storageProfile"]["osDisk"]
        new_os = re.sub(r"[^A-Za-z0-9_.-]", "-", f"{osd['name']}-rb-{stamp}")[:80]
        zone = (vmj.get("zones") or [None])[0]
        sku = (snaps["os"] or {}).get("disk_sku") or "Premium_LRS"
        cmd = ["disk", "create", "-g", rg, "-n", new_os, "--source", snaps["os"]["id"], "--sku", sku, "--location", vmj["location"]]
        if zone:
            cmd += ["--zone", zone]
        if snaps.get("os_gen"):
            cmd += ["--hyper-v-generation", snaps["os_gen"]]
        az(*cmd, subscription=sub, mutating=True, describe="OS disk from snapshot")
        new_os_id = f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Compute/disks/{new_os}"
        data = vmj["storageProfile"].get("dataDisks") or []
        if restore_data_from_snapshots:
            data = []
            for s in snaps.get("data") or []:
                orig = next(x for x in vmj["storageProfile"]["dataDisks"] if x["lun"] == s["lun"])
                dn = re.sub(r"[^A-Za-z0-9_.-]", "-", f"{orig['name']}-rb-{stamp}")[:80]
                c = ["disk", "create", "-g", rg, "-n", dn, "--source", s["id"], "--sku", s.get("disk_sku") or "Premium_LRS",
                     "--location", vmj["location"]] + (["--zone", zone] if zone else [])
                az(*c, subscription=sub, mutating=True, describe=f"data disk LUN {s['lun']} from snapshot")
                data.append({**orig, "managedDisk": {"id": f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Compute/disks/{dn}"}})
        if exists:
            sets = ["storageProfile.osDisk.deleteOption=Detach"]
            sets += [f"storageProfile.dataDisks[{i}].deleteOption=Detach" for i, _ in enumerate(exists["storageProfile"].get("dataDisks") or [])]
            sets += [f"networkProfile.networkInterfaces[{i}].deleteOption=Detach" for i, _ in enumerate(exists["networkProfile"]["networkInterfaces"])]
            az.try_("vm", "deallocate", "-g", rg, "-n", name, subscription=sub, mutating=True, parse=False)
            az("vm", "update", "-g", rg, "-n", name, "--set", *sets, subscription=sub, mutating=True, describe="deleteOption=Detach")
            az("vm", "delete", "-g", rg, "-n", name, "--yes", subscription=sub, mutating=True, parse=False,
               describe="delete migrated VM object (disks + NICs kept)")
        az(*create_args(vmj, name, rg, new_os_id, orig_size, sec,
                        secure_boot=((vmj.get("securityProfile") or {}).get("uefiSettings") or {}).get("secureBootEnabled", True),
                        nvme=(vmj["storageProfile"].get("diskControllerType") == "NVMe")),
           subscription=sub, mutating=True, describe="recreate original VM", timeout=3600)
        for dd in sorted(data, key=lambda x: x["lun"]):
            az(*data_disk_attach_args(rg, name, dd), subscription=sub, mutating=True, describe=f"attach LUN {dd['lun']}")
        # put back the original deleteOption values (az vm create --attach-os-disk defaults to Detach)
        sets = []
        if osd.get("deleteOption") and osd["deleteOption"] != "Detach":
            sets.append(f"storageProfile.osDisk.deleteOption={osd['deleteOption']}")
        for i, dd in enumerate(sorted(data, key=lambda x: x["lun"])):
            if dd.get("deleteOption") and dd["deleteOption"] != "Detach":
                sets.append(f"storageProfile.dataDisks[{i}].deleteOption={dd['deleteOption']}")
        for i, n in enumerate(vmj["networkProfile"]["networkInterfaces"]):
            if n.get("deleteOption") and n["deleteOption"] != "Detach":
                sets.append(f"networkProfile.networkInterfaces[{i}].deleteOption={n['deleteOption']}")
        if sets:
            az("vm", "update", "-g", rg, "-n", name, "--set", *sets, subscription=sub, mutating=True, describe="restore deleteOption")
        bd = (vmj.get("diagnosticsProfile") or {}).get("bootDiagnostics") or {}
        if bd.get("enabled"):
            az("vm", "boot-diagnostics", "enable", "-g", rg, "-n", name, *(["--storage", bd["storageUri"]] if bd.get("storageUri") else []),
               subscription=sub, mutating=True, parse=False)
        az.log(f"   the migrated OS disk {osd['name']} was kept (delete it once the rollback is validated)")
    st["status"] = f"rolled-back-{mode}" if not az.dry_run else f"dry-run-rollback-{mode}"
    st["rolled_back"] = ts()
    if not az.dry_run:
        _save(d / "state.json", st)
    return st
