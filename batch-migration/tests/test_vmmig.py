import datetime
"""Offline unit tests: python -m unittest discover -s tests  (run from batch-migration/)."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vmmig import discover, rules, sizes, spreadsheet  # noqa: E402
from vmmig.migrate import Migrator, create_args, rollback, write_rollback_plan  # noqa: E402

XLSX = os.environ.get("VMMIG_TEST_XLSX", r"C:\Users\jpontvianne\Documents\Azure\ST\VMLifeCycleAndPricingUpdate"
                                          r"\Target_Models_by_Microsoft__Capgemini_V2.4_Updated.xlsx")
SUB = "00000000-0000-0000-0000-000000000001"


def vm_json(name="vm1", size="Standard_B2ms", os_type="Windows", data=1, zone=None):
    rid = f"/subscriptions/{SUB}/resourceGroups/rg1/providers/Microsoft.Compute/virtualMachines/{name}"
    return {
        "id": rid, "name": name, "location": "westeurope", "zones": [zone] if zone else None,
        "hardwareProfile": {"vmSize": size}, "licenseType": "Windows_Server" if os_type == "Windows" else None,
        "storageProfile": {"osDisk": {"name": f"{name}-os", "osType": os_type, "managedDisk": {"id": f"/subscriptions/{SUB}/resourceGroups/rg1/providers/Microsoft.Compute/disks/{name}-os"}, "deleteOption": "Delete"},
                           "dataDisks": [{"name": f"{name}-d{i}", "lun": i, "caching": "ReadOnly",
                                          "managedDisk": {"id": f"/subscriptions/{SUB}/resourceGroups/rg1/providers/Microsoft.Compute/disks/{name}-d{i}"}}
                                         for i in range(data)]},
        "networkProfile": {"networkInterfaces": [{"id": f"/subscriptions/{SUB}/resourceGroups/rg1/providers/Microsoft.Network/networkInterfaces/{name}-nic", "primary": True}]},
        "tags": {"env": "test"}, "identity": {"type": "SystemAssigned"},
        "diagnosticsProfile": {"bootDiagnostics": {"enabled": True}},
    }


def facts(os_type="Windows", size="Standard_B2ms", gen="V1", guest=None, **kw):
    vj = vm_json(size=size, os_type=os_type)
    f = {
        "name": "vm1", "resource_group": "rg1", "subscription_id": SUB, "location": "westeurope", "size": size,
        "os_type": os_type, "hyperv_gen": gen, "security_type": "Standard", "controller": "SCSI",
        "image": {"publisher": "MicrosoftWindowsServer", "offer": "WindowsServer", "sku": "2019-Datacenter"} if os_type == "Windows"
        else {"publisher": "Canonical", "offer": "0001-com-ubuntu-server-jammy", "sku": "22_04-lts"},
        "vm_json": vj, "nics": [{"id": vj["networkProfile"]["networkInterfaces"][0]["id"], "delete_option": "Delete", "accel": False}],
        "os_disk": {"id": vj["storageProfile"]["osDisk"]["managedDisk"]["id"], "name": "vm1-os", "managed": True, "sku": "Premium_LRS",
                    "delete_option": "Delete"},
        "data_disks": [{"id": d["managedDisk"]["id"], "name": d["name"], "lun": d["lun"], "managed": True, "sku": "Premium_LRS",
                        "delete_option": "Detach"} for d in vj["storageProfile"]["dataDisks"]],
        "locks": [], "backup": {"protected": False}, "extensions": [], "errors": [], "power_state": "running",
        "guest": guest,
    }
    f.update(kw)
    return f


WIN_OK = {"ok": True, "caption": "Microsoft Windows Server 2019 Datacenter", "build": 17763, "partition_style": "MBR",
          "mbr2gpt_present": True, "partition_count": 2, "mbr2gpt_validate_ok": True, "stornvme_present": True,
          "stornvme_start": 3, "c_free_gb": 60, "pagefile_on_temp": True}
LNX_OK = {"ok": True, "distro_id": "ubuntu", "version_id": "22.04", "pttype": "gpt", "efi_partition": "/dev/sda15",
          "efi_in_fstab": "yes", "tainted": "0", "initramfs_tool": "update-initramfs", "fstab_sdx": "0",
          "initramfs_nvme": "OK", "initramfs_pci_hyperv": "OK"}


class TestSizes(unittest.TestCase):
    def test_norm_and_transforms(self):
        self.assertEqual(sizes.norm("D4ads_v6"), "Standard_D4ads_v6")
        self.assertIsNone(sizes.norm("#N/A"))
        self.assertEqual(sizes.with_temp_disk("Standard_D2als_v6", True), "Standard_D2alds_v6")
        self.assertEqual(sizes.with_temp_disk("Standard_D4ds_v6", False), "Standard_D4s_v6")
        self.assertEqual(sizes.swap_vendor("Standard_D4ds_v6"), "Standard_D4ads_v6")
        v5 = sizes.v5_equivalent("Standard_D4ads_v6", want_temp=True)
        self.assertTrue(v5.endswith("_v5"))
        self.assertTrue(sizes.get(v5).gen1_ok)

    def test_catalog_flags(self):
        self.assertTrue(sizes.get("Standard_D2ds_v6").nvme_only)
        self.assertFalse(sizes.get("Standard_D2ds_v6").gen1_ok)
        self.assertTrue(sizes.get("Standard_B2s_v2").gen1_ok)
        self.assertFalse(sizes.get("Standard_A4_v2").trusted_launch)

    def test_live_sku_nvme_temp_disk(self):
        # v6 reports its local disk as NvmeDiskSizeInMiB with MaxResourceVolumeMB=0 (seen live)
        sku = {"name": "Standard_D2ds_v6", "capabilities": [
            {"name": "vCPUs", "value": "2"}, {"name": "MemoryGB", "value": "8"},
            {"name": "MaxResourceVolumeMB", "value": "0"}, {"name": "NvmeDiskSizeInMiB", "value": "112640"},
            {"name": "HyperVGenerations", "value": "V2"}, {"name": "DiskControllerTypes", "value": "NVMe"}]}
        self.assertEqual(sizes.spec_from_sku(sku).temp_gb, 110)
        self.assertFalse(sizes.spec_from_sku(sku).resource_disk)  # NVMe temp disk is not a resource disk
        self.assertTrue(sizes.get("Standard_D2ds_v5").resource_disk)
        sku["name"] = "Standard_D2s_v6"
        sku["capabilities"] = [c for c in sku["capabilities"] if c["name"] != "NvmeDiskSizeInMiB"]
        self.assertEqual(sizes.spec_from_sku(sku).temp_gb, 0)


@unittest.skipUnless(Path(XLSX).exists(), "customer spreadsheet not available")
class TestSpreadsheet(unittest.TestCase):
    def test_load(self):
        rows = spreadsheet.load_xlsx(XLSX)
        self.assertEqual(len(rows), 152)
        r = next(x for x in rows if x.name == "azubl00003")
        self.assertEqual(r.size, "Standard_B4ms")
        self.assertEqual(r.subscription, "SharedProd")
        labels = {lb for c in r.candidates for lb in c["labels"]}
        self.assertIn("CG AMD", labels)
        self.assertTrue(any(x.note for x in rows if x.migration_status.lower() == "migrated"))

    def test_roundtrip_write(self):
        rows = spreadsheet.load_xlsx(XLSX)[:5]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.xlsx"
            spreadsheet.write_xlsx(rows, p)
            back = spreadsheet.load_xlsx(p)
        self.assertEqual([r.name for r in back], [r.name for r in rows])
        self.assertEqual(back[0].size, rows[0].size)
        self.assertTrue(back[0].candidates)


class TestResourceIds(unittest.TestCase):
    def test_csv(self):
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as t:
            t.write(f"/subscriptions/{SUB}/resourceGroups/rg1/providers/Microsoft.Compute/virtualMachines/vmA,D4ads_v6\n#comment\n")
        rows = spreadsheet.load_resource_ids(t.name)
        os.unlink(t.name)
        self.assertEqual(rows[0].name, "vmA")
        self.assertEqual(rows[0].candidates[0]["size"], "Standard_D4ads_v6")


class TestRules(unittest.TestCase):
    def d(self, f, t, row=None):
        return rules.decide(f, t, row or {})

    def test_win2019_gen1_to_d_v6_go_inplace(self):
        # no SCSI resource disk on the current size -> in-place modernisation
        a = self.d(facts(size="Standard_D2s_v5", guest=WIN_OK), "Standard_D2s_v6")
        self.assertEqual(a["status"], rules.GO, a)
        self.assertEqual(a["path"], "modernize-inplace")
        ids = [s["id"] for s in a["plan"]]
        for s in ("snapshot", "guest_win_a", "guest_win_b", "trusted_launch", "tag_nvme", "resize_nvme"):
            self.assertIn(s, ids)
        self.assertLess(ids.index("snapshot"), ids.index("guest_win_a"))

    def test_win_resource_disk_to_v6_always_rebuild(self):
        # Azure (seen live): DS2_v2 -> D2ads_v6 'changing from resource disk to non-resource disk VM size is not allowed'
        for t in ("Standard_D2ds_v6", "Standard_D2s_v6"):
            a = self.d(facts(guest=WIN_OK), t)
            self.assertEqual(a["path"], "modernize-rebuild", t)
            self.assertIn("rebuild", [s["id"] for s in a["plan"]])
            self.assertNotIn("resize_nvme", [s["id"] for s in a["plan"]])
            self.assertIsNone(a["alternative"])
        a = self.d(facts(guest=WIN_OK), "Standard_D2s_v5")
        self.assertEqual(a["path"], "rebuild")
        self.assertEqual(a["alternative"], "Standard_D2ds_v5")

    def test_ws2016_not_feasible_v5_alternative(self):
        g = dict(WIN_OK, caption="Microsoft Windows Server 2016 Datacenter", build=14393)
        a = self.d(facts(guest=g, image={"publisher": "MicrosoftWindowsServer", "sku": "2016-Datacenter"}), "Standard_D2ds_v6")
        self.assertEqual(a["status"], rules.NOT_FEASIBLE)
        self.assertIn("WS2016_NO_MBR2GPT", [i["code"] for i in a["blockers"]])
        self.assertTrue(a["alternative"].endswith("_v5"))
        alt = self.d(facts(guest=g, image={"publisher": "MicrosoftWindowsServer", "sku": "2016-Datacenter"}), a["alternative"])
        self.assertEqual(alt["status"], rules.GO)
        self.assertEqual(alt["path"], "resize")

    def test_mbr2gpt_validate_failure(self):
        g = dict(WIN_OK, mbr2gpt_validate_ok=False, mbr2gpt_log_tail="Cannot find room for the EFI system partition")
        a = self.d(facts(guest=g), "Standard_D2ds_v6")
        self.assertIn("MBR2GPT_VALIDATE", [i["code"] for i in a["blockers"]])

    def test_debian_gen1_blocked(self):
        g = dict(LNX_OK, distro_id="debian", version_id="11")
        a = self.d(facts("Linux", guest=g, image={"publisher": "Debian", "offer": "debian-11"}), "Standard_D2ds_v6")
        self.assertEqual(a["status"], rules.NOT_FEASIBLE)
        self.assertIn("LINUX_GEN1_UNSUPPORTED", [i["code"] for i in a["blockers"]])

    def test_ubuntu_go_and_unsigned_modules(self):
        a = self.d(facts("Linux", guest=LNX_OK), "Standard_D2ads_v6")
        self.assertEqual(a["status"], rules.GO, a)
        self.assertIn("guest_linux", [s["id"] for s in a["plan"]])
        a2 = self.d(facts("Linux", guest=dict(LNX_OK, unsigned_modules="falcon_lsm")), "Standard_D2ads_v6")
        self.assertFalse(a2["flags"]["secure_boot"])

    def test_linux_mbr_blocks(self):
        a = self.d(facts("Linux", guest=dict(LNX_OK, pttype="dos", efi_partition="")), "Standard_D2ds_v6")
        self.assertIn("LINUX_MBR", [i["code"] for i in a["blockers"]])

    def test_ade_linux_nvme(self):
        a = self.d(facts("Linux", guest=LNX_OK, ade=True), "Standard_D2ds_v6")
        self.assertIn("ADE_LINUX_NVME", [i["code"] for i in a["blockers"]])

    def test_backup_standard_policy(self):
        a = self.d(facts(guest=WIN_OK, backup={"protected": True, "policy": "DefaultPolicy", "policy_type": "Standard"}), "Standard_D2ds_v6")
        self.assertEqual(a["status"], rules.ACTION)
        self.assertIn("BACKUP_STANDARD", [i["code"] for i in a["actions"]])

    def test_av2_staging(self):
        a = self.d(facts("Linux", size="Standard_A4_v2", guest=LNX_OK), "Standard_D4lds_v6")
        self.assertTrue(a["flags"]["staging"])
        self.assertIn("resize_staging", [s["id"] for s in a["plan"]])

    def test_nic_limit(self):
        f = facts("Linux", guest=LNX_OK)
        f["nics"] = f["nics"] * 5
        a = self.d(f, "Standard_D2ads_v6")
        self.assertIn("NIC_LIMIT", [i["code"] for i in a["blockers"]])

    def test_sku_unavailable_in_region(self):
        live = {"Standard_D2ads_v6": sizes.get("Standard_D2ads_v6")}
        a = self.d(facts("Linux", guest=LNX_OK, region_specs=live), "Standard_D2ds_v6")
        self.assertIn("SKU_UNAVAILABLE", [i["code"] for i in a["blockers"]])
        self.assertEqual(a["alternative"], "Standard_D2ads_v6")

    def test_amd_only_f_v6_unavailable_offers_intel_v6(self):
        live = {"Standard_D2ls_v6": sizes.get("Standard_D2ls_v6")}
        a = self.d(facts("Linux", guest=LNX_OK, region_specs=live), "Standard_F2als_v6")
        self.assertIn("SKU_UNAVAILABLE", [i["code"] for i in a["blockers"]])
        self.assertEqual(a["alternative"], "Standard_D2ls_v6")

    def test_no_guest_incomplete_and_v5_plain_resize(self):
        a = self.d(facts(guest=None), "Standard_D2ds_v6")
        self.assertEqual(a["status"], rules.INCOMPLETE)
        b = self.d(facts(guest=None), "Standard_D2ds_v5")
        self.assertEqual(b["status"], rules.GO)
        self.assertEqual(b["path"], "resize")

    def test_already_on_target_and_scale_set(self):
        self.assertEqual(self.d(facts(size="Standard_D2ds_v6"), "Standard_D2ds_v6")["status"], rules.OUT_OF_SCOPE)
        self.assertEqual(self.d(facts(vmss_id="/x"), "Standard_D2ds_v6")["status"], rules.OUT_OF_SCOPE)

    def test_already_migrated_current_generation(self):
        # live: spreadsheet says B1ms but the VM already runs its v5 fallback
        a = self.d(facts(size="Standard_D2lds_v5", guest=WIN_OK), "Standard_D2als_v6", {"size": "Standard_B1ms"})
        self.assertEqual(a["status"], rules.OUT_OF_SCOPE)
        self.assertTrue(any("B1ms" in i["message"] for i in a["info"]))  # price / EOL info lines follow it
        self.assertEqual(self.d(facts(size="Standard_B2s_v2"), "Standard_D4als_v6", {"size": "B2ms"})["status"], rules.OUT_OF_SCOPE)
        # loaded from a resource-ID CSV (no spreadsheet size): a v5 -> v6 move stays allowed
        self.assertNotEqual(self.d(facts(size="Standard_D2s_v5", guest=WIN_OK), "Standard_D2s_v6")["status"], rules.OUT_OF_SCOPE)

    def test_d_is_old_system_reserved(self):
        g = dict(WIN_OK, d_on_boot_disk=True, d_label="System Reserved", d_size_gb=0.5, d_user_items=[])
        codes = [i["code"] for i in self.d(facts(guest=g), "Standard_D2ds_v6")["warnings"]]
        self.assertIn("D_SYSTEM_RESERVED", codes)
        self.assertNotIn("TEMP_DATA", codes)

    def test_offline_row(self):
        from vmmig.collect import facts_offline
        row = {"name": "azubw00010", "resource_group": "rg", "subscription": "S", "size": "Standard_B2ms", "temp_disk": "Yes - 16GB"}
        a = rules.decide(facts_offline(row), "Standard_D2ds_v6", row)
        self.assertEqual(a["status"], rules.INCOMPLETE)
        self.assertTrue(a["os"]["windows"])
        # lab-style name: OS not guessable -> no 'Linux' wording, and no plain-resize GO across the temp-disk boundary
        row = {"name": "lab-b1ms-1", "size": "Standard_B1ms", "temp_disk": "Yes - 4GB"}
        a = rules.decide(facts_offline(row), "Standard_B2ls_v2", row)
        self.assertEqual(a["status"], rules.INCOMPLETE)
        self.assertIn("OS_TYPE", [i["code"] for i in a["incomplete"]])
        a = rules.decide(facts_offline(row), "Standard_D2ds_v6", row)
        self.assertNotIn("Linux", " ".join(i["message"] for i in a["warnings"]))


class TestCreateArgs(unittest.TestCase):
    def test_args(self):
        vj = vm_json(zone="2")
        a = create_args(vj, "vm1", "rg1", "OSID", "Standard_D2ds_v6", "TrustedLaunch", secure_boot=False, nvme=True)
        s = " ".join(a)
        self.assertIn("--attach-os-disk OSID", s)
        self.assertIn("--zone 2", s)
        self.assertIn("--enable-secure-boot false", s)
        self.assertIn("--disk-controller-type NVMe", s)
        self.assertIn("--license-type Windows_Server", s)
        self.assertIn("[system]", a)
        b = create_args(vj, "vm1", "rg1", "OSID", "Standard_B2ms", "Standard")
        self.assertIn("Standard", b[b.index("--security-type") + 1])
        self.assertNotIn("--disk-controller-type", b)


class FakeAz:
    """Records calls; answers read-only calls from canned facts (dry-run executor test)."""

    def __init__(self, f):
        self.f, self.calls, self.dry_run, self.log_file = f, [], True, None
        self.echo = lambda *_: None

    def log(self, m):
        pass

    def __call__(self, *args, mutating=False, **kw):
        self.calls.append((args, mutating))
        return None

    def try_(self, *a, default=None, **kw):
        self.calls.append((a, False))
        return default

    def run_command(self, *a, mutating=False, **kw):
        self.calls.append((("run-command", kw.get("describe")), mutating))
        return None


class TestMigrateDryRun(unittest.TestCase):
    def test_plan_executed_without_reads_mutating(self):
        import vmmig.migrate as M
        f = facts(guest=WIN_OK)
        orig = M.collect
        M.collect = lambda *a, **k: f
        try:
            with tempfile.TemporaryDirectory() as d:
                az = FakeAz(f)
                m = Migrator(az, d)
                st = m.migrate({}, SUB, "rg1", "vm1", "Standard_D2ds_v6")
                self.assertEqual(st["status"], "dry-run", st)
                self.assertIn("trusted_launch", st["done"])
                vmdir = Path(st["dir"])
                self.assertTrue((vmdir / "rollback.sh").exists())
                self.assertIn("NOT VALIDATED FOR PRODUCTION", (vmdir / "rollback.sh").read_text(encoding="utf-8"))
                muts = [c[0] for c in az.calls if c[1]]
                first_guest = next(i for i, c in enumerate(muts) if c[0] == "run-command")
                first_snap = next(i for i, c in enumerate(muts) if c[:2] == ("snapshot", "create"))
                self.assertLess(first_snap, first_guest, "snapshots must be taken before any guest change")
                self.assertTrue(any("--security-type" in c for c in muts))
        finally:
            M.collect = orig

    def test_rollback_b_dry_run(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            vj = vm_json()
            snaps = {"stamp": "1", "os_gen": "V1", "os": {"id": "SNAPID", "disk_sku": "Premium_LRS"}, "data": []}
            (p / "vm.json").write_text(json.dumps(vj))
            (p / "snapshots.json").write_text(json.dumps(snaps))
            (p / "state.json").write_text(json.dumps({"done": ["precheck", "snapshot", "trusted_launch"]}))
            write_rollback_plan(p, vj, snaps, SUB, {"target": "Standard_D2ds_v6", "path": "modernize-inplace"})
            az = FakeAz({})
            rollback(az, d, "auto")
            muts = [c[0] for c in az.calls if c[1]]
            self.assertTrue(any(c[:2] == ("disk", "create") and "--hyper-v-generation" in c for c in muts))
            self.assertTrue(any(c[:2] == ("vm", "create") for c in muts))
            self.assertTrue(any(c[:2] == ("vm", "update") and "storageProfile.osDisk.deleteOption=Delete" in c for c in muts),
                            "rollback B must restore the original deleteOption")

SUB = "11111111-1111-1111-1111-111111111111"
VM_ID = f"/subscriptions/{SUB}/resourceGroups/RG-App/providers/Microsoft.Compute/virtualMachines/vm1"
ARG_VMS = [
    {"id": VM_ID, "name": "vm1", "resourceGroup": "RG-App", "subscriptionId": SUB, "location": "westeurope",
     "size": "Standard_DS3_v2", "osType": "Windows", "hyperVGen": "V1", "controller": "", "power": "PowerState/running",
     "osDisk": {"name": "vm1-os", "managedDisk": {"id": VM_ID.replace("virtualMachines/vm1", "disks/VM1-OS")}},
     "dataDisks": [{"lun": 0, "name": "vm1-data", "writeAcceleratorEnabled": False,
                    "managedDisk": {"id": VM_ID.replace("virtualMachines/vm1", "disks/vm1-data")}}],
     "nics": [{"id": VM_ID.replace("Microsoft.Compute/virtualMachines/vm1", "Microsoft.Network/networkInterfaces/vm1-nic")}]},
    {"id": VM_ID.replace("vm1", "vm2"), "name": "vm2", "resourceGroup": "RG-App", "subscriptionId": SUB,
     "location": "swedencentral", "size": "Standard_D4s_v5", "osType": "Linux", "hyperVGen": "V2", "osDisk": {}},
]
ARG_DISKS = [
    {"id": VM_ID.replace("virtualMachines/vm1", "disks/vm1-os").lower(), "name": "vm1-os", "sku": "Premium_LRS",
     "sizeGb": 128, "hyperVGen": "V1", "controllers": ""},
    {"id": VM_ID.replace("virtualMachines/vm1", "disks/vm1-data").lower(), "name": "vm1-data", "sku": "StandardSSD_LRS",
     "sizeGb": 256, "maxShares": 2},
]
ARG_NICS = [{"id": "nic1", "name": "vm1-nic", "vm": VM_ID.lower(), "accel": True, "ipName": "ipconfig1",
             "privateIp": "10.0.0.4", "allocation": "Dynamic", "primaryIp": True}]


class TestDiscover(unittest.TestCase):
    def test_price_impact_in_assessment(self):
        a = rules.decide(facts(guest=WIN_OK), "Standard_D2ads_v6")  # B2ms in westeurope
        p = a["price_impact"]
        self.assertEqual((p["codes"], p["target_codes"], p["target_regional_pct"]), (["LEGACY_V1V2"], ["REGIONAL_2027"], 9))
        self.assertTrue(any(i["code"] == "PRICE_2027" for i in a["info"]))
        p = rules.decide(facts(size="Standard_D4s_v5", location="northeurope", guest=WIN_OK), "Standard_D4ds_v6")["price_impact"]
        self.assertEqual((p["codes"], p["regional_pct"], p["legacy"]), (["REGIONAL_2027"], 17, False))
        p = discover.price_impact("Standard_DS2_v2", "Standard_D2s_v7", "francecentral")
        self.assertEqual((p["codes"], p["target_codes"]), (["LEGACY_V1V2"], ["NOT_IMPACTED"]))  # Dsv7 excluded
        self.assertIn("excluded", p["summary"])
        p = discover.price_impact("Standard_D4s_v5", None, "swedencentral")
        self.assertFalse(p["impacted"])
        self.assertIn("not evaluated", discover.price_impact("Standard_A2_v2", None, None)["summary"])

    def test_end_of_life(self):
        cases = {"Standard_DS2_v2": "2028-05-01", "Standard_F4s_v2": "2028-11-15", "Standard_D2s_v3": "2029-11-15",
                 "Standard_DC1s_v3": "2029-10-31", "Standard_D4as_v6": None, "Standard_D4s_v5": None}
        for size, date in cases.items():
            self.assertEqual((discover.retirement(size) or {}).get("date"), date, size)
        self.assertEqual(discover.retirement("Standard_A2", today=datetime.date(2026, 1, 1))["status"], "Retired")
        a = rules.decide(facts(size="Standard_DS2_v2", guest=WIN_OK), "Standard_D2s_v6")
        self.assertEqual((a["end_of_life"]["current"]["date"], a["end_of_life"]["target"]), ("2028-05-01", None))
        self.assertTrue(any(i["code"] == "EOL" for i in a["info"]))
        self.assertIsNone(rules.decide(facts(size="Standard_D4s_v5", guest=WIN_OK), "Standard_D4s_v6")["end_of_life"]["current"])
        self.assertEqual(rules.decide(facts(size="Standard_D4s_v5", guest=WIN_OK), "Standard_D4s_v6")["power_state"], "running")

    def test_impact_rules(self):
        cases = [("Standard_DS2_v2", "westeurope", ["LEGACY_V1V2"], None),      # excluded from regional, legacy instead
                 ("Standard_D4s_v5", "northeurope", ["REGIONAL_2027"], 17),
                 ("Standard_D4s_v5", "swedencentral", ["NOT_IMPACTED"], None),
                 ("Standard_D4ds_v7", "westeurope", ["NOT_IMPACTED"], None),    # Intel v7 exclusion list
                 ("Standard_D4as_v7", "westeurope", ["REGIONAL_2027"], 9),      # AMD v7 is not excluded
                 ("Standard_B2s_v2", "francecentral", ["REGIONAL_2027"], 11),   # Bsv2 is not legacy
                 ("Standard_B2ms", "eastus", ["LEGACY_V1V2"], None),            # B v1
                 ("Standard_F4s_v2", "eastus", ["LEGACY_V1V2"], None)]
        for size, loc, codes, pct in cases:
            i = discover.impact(size, loc)
            self.assertEqual((i["codes"], i["regional_pct"]), (codes, pct), size + " " + loc)

    def test_targets(self):
        t = [c["short"] for c in discover.propose_targets("Standard_DS3_v2", "Windows", "westeurope")]
        self.assertEqual(t[:3], ["D4ds_v7", "D4ads_v6", "D4ds_v6"])  # temp disk kept, excluded v7 first
        self.assertNotIn("D4s_v7", t)  # Windows cannot drop the temp disk in place
        self.assertIn("D4s_v7", [c["short"] for c in discover.propose_targets("Standard_DS3_v2", "Linux", "westeurope")])
        # memory-optimised legacy names: D13_v2 = 8 vCPU / 56 GiB, G2 = 4 vCPU / 56 GiB (never less RAM)
        self.assertEqual(discover.propose_targets("Standard_D13_v2", "Windows")[0]["short"], "E8ds_v7")
        self.assertEqual(discover.propose_targets("Standard_G2", "Windows")[0]["short"], "E8ds_v7")
        self.assertEqual([c["short"] for c in discover.propose_targets("Standard_B2ms", "Linux")], ["B2s_v2", "B2as_v2"])
        live = {"Standard_D4ds_v7": sizes.SizeSpec("Standard_D4ds_v7", 4, 16, 220, available=False, restriction="NotAvailableForSubscription")}
        live.update({n: sizes.SizeSpec(n, 4, 16, 150) for n in ("Standard_D4ads_v6", "Standard_D4ds_v6", "Standard_D4ads_v5")})
        t = discover.propose_targets("Standard_DS3_v2", "Windows", "westeurope", live)
        self.assertEqual((t[0]["short"], t[-1]["short"], t[-1]["available"]), ("D4ads_v6", "D4ds_v7", False))

    def test_disk_effort(self):
        win1 = {"os_type": "Windows", "hyperv_gen": "V1"}
        self.assertEqual(discover.disk_effort({"sku": "Premium_LRS", "controllers": "SCSI, NVMe"}, "os",
                                              {"os_type": "Linux", "hyperv_gen": "V2"})["effort"], "None")
        self.assertEqual(discover.disk_effort({"sku": "Premium_LRS"}, "os", win1)["effort"], "Medium")
        self.assertEqual(discover.disk_effort({"sku": "Premium_LRS", "max_shares": 2}, "data", win1)["effort"], "High")
        self.assertEqual(discover.disk_effort({"sku": "Premium_LRS", "write_accel": True}, "data", win1)["effort"], "Blocker")
        self.assertEqual(discover.disk_effort({"sku": "Premium_LRS", "ade": True}, "data", {"os_type": "Linux"})["effort"], "High")

    def test_build_report_and_exports(self):
        rows = discover.build_report(ARG_VMS, ARG_DISKS, ARG_NICS, {SUB: "Prod"})
        self.assertEqual([r["name"] for r in rows], ["vm1", "vm2"])  # impacted first
        r = rows[0]
        self.assertEqual((r["subscription"], r["impacted"], r["series"]), ("Prod", True, "DSv2"))
        self.assertEqual([(d["role"], d["type"], d["effort"]) for d in r["disks"]],
                         [("os", "Premium SSD (LRS)", "Medium"), ("data", "Standard SSD (LRS)", "High")])  # mixed-case IDs joined
        self.assertEqual((r["disk_effort"], r["nics"][0]["ips"][0]["private_ip"]), ("High", "10.0.0.4"))
        self.assertFalse(rows[1]["impacted"])
        self.assertEqual(rows[1]["targets"], [])
        s = discover.summarize(rows)
        self.assertEqual((s["vms"], s["impacted"], s["legacy"], s["by_region"]), (2, 1, 1, {"westeurope": 1}))
        self.assertEqual(len(list(discover.csv_rows(rows))[0]), len(discover.CSV_HEADER))
        vr = discover.to_vmrows(rows)
        self.assertEqual((len(vr), vr[0].resource_id, vr[0].candidates[0]["size"]), (1, VM_ID, "Standard_D4ds_v7"))
        with tempfile.TemporaryDirectory() as d:  # generic "Target <label>" columns keep their label on reload
            spreadsheet.write_xlsx(vr, os.path.join(d, "x.xlsx"))
            back = spreadsheet.load_xlsx(os.path.join(d, "x.xlsx"))
        self.assertEqual(back[0].candidates[0]["labels"], [vr[0].candidates[0]["labels"][0]])

    def test_end_of_life_only_vms_get_targets_and_power_state(self):
        base = {"resourceGroup": "rg", "subscriptionId": SUB, "location": "swedencentral", "osType": "Linux", "osDisk": {}}
        vms = [{**base, "id": VM_ID.replace("vm1", "eol"), "name": "eol", "size": "Standard_D2s_v3", "power": "PowerState/deallocated"},
               {**base, "id": VM_ID.replace("vm1", "gpu"), "name": "gpu", "size": "Standard_NC6s_v3"},
               {**base, "id": VM_ID.replace("vm1", "ok"), "name": "ok", "size": "Standard_D2s_v5", "power": "PowerState/running"}]
        rows = {r["name"]: r for r in discover.build_report(vms, [], [])}
        eol = rows["eol"]
        self.assertEqual((eol["impacted"], eol["modernize"], eol["power"]), (False, True, "deallocated"))
        self.assertEqual(eol["targets"][0]["short"], "D2ds_v7")
        self.assertIn("retirement guide", rows["gpu"]["targets_note"])
        self.assertEqual((rows["ok"]["modernize"], rows["ok"]["targets"], rows["ok"]["targets_note"]), (False, [], ""))
        s = discover.summarize(list(rows.values()))
        self.assertEqual((s["impacted"], s["eol"], s["eol_only"], s["modernize"]), (0, 2, 2, 2))
        self.assertEqual(s["by_power"], {"deallocated": 1, "unknown": 1, "running": 1})
        vr = {r.name: r for r in discover.to_vmrows(list(rows.values()))}
        self.assertEqual((sorted(vr), vr["eol"].power, vr["eol"].candidates[0]["size"]), (["eol", "gpu"], "deallocated", "Standard_D2ds_v7"))


class TestLoadMetrics(unittest.TestCase):
    class FakeAz:
        def __init__(self, cpu=None, mem=None, err=None, mem_err=None):
            self.cpu, self.mem, self.err, self.mem_err = cpu, mem, err, mem_err

        def __call__(self, *args, **kw):
            from vmmig.azcli import AzError
            is_mem = "Available Memory Bytes" in args
            e = self.mem_err if is_mem else self.err
            if e:
                raise AzError(list(args), 1, e)
            return self.mem if is_mem else self.cpu

    @staticmethod
    def series(field_vals):
        return {"value": [{"timeseries": [{"data": [dict(fv) for fv in field_vals]}]}]}

    def test_cpu_and_memory(self):
        from vmmig.collect import load_metrics
        cpu = self.series([{"average": 10, "maximum": 60}, {"average": 30, "maximum": 90}, {"average": None}])
        gib = 1024 ** 3
        mem = self.series([{"average": 6 * gib, "minimum": 5 * gib}, {"average": 2 * gib, "minimum": 1 * gib}])
        L = load_metrics(self.FakeAz(cpu, mem), SUB, "/x/vm", 8)
        self.assertEqual((L["cpu_peak"], L["cpu_max"], L["cpu_avg"], L["hours"]), (30, 90, 20, 2))
        self.assertEqual((L["mem_peak"], L["mem_max"], L["mem_avg"], L["reason"], L["mem_reason"]), (75, 88, 50, None, None))

    def test_reasons(self):
        from vmmig.collect import load_metrics
        L = load_metrics(self.FakeAz(err="ERROR: (AuthorizationFailed) The client does not have authorization"), SUB, "/x", 8)
        self.assertIn("Monitoring Reader", L["reason"]); self.assertIsNone(L["cpu_peak"])
        self.assertIn("no CPU data", load_metrics(self.FakeAz(cpu={"value": []}), SUB, "/x", 8)["reason"])
        L = load_metrics(self.FakeAz(cpu=self.series([{"average": 5}]), mem={"value": []}), SUB, "/x", 8)
        self.assertEqual((L["cpu_peak"], L["mem_peak"]), (5, None)); self.assertIn("Available Memory Bytes", L["mem_reason"])
        self.assertIn("memory size unknown", load_metrics(self.FakeAz(cpu=self.series([{"average": 5}])), SUB, "/x", None)["mem_reason"])

    def test_decide_and_offline_carry_load(self):
        from vmmig.collect import facts_offline
        f = facts(); f["load"] = {"cpu_peak": 12}
        self.assertEqual(rules.decide(f, "Standard_D2as_v6")["load"], {"cpu_peak": 12})
        row = {"name": "x", "size": "Standard_B2ms", "resource_group": "rg", "subscription": SUB}
        self.assertIn("offline", facts_offline(row)["load"]["reason"])


class TestPricing(unittest.TestCase):
    @staticmethod
    def item(sku, price, prod="Virtual Machines Dasv6 Series", name="D2as v6", eff="2024-09-01T00:00:00Z"):
        return {"armSkuName": sku, "skuName": name, "productName": prod, "retailPrice": price, "type": "Consumption",
                "unitOfMeasure": "1 Hour", "effectiveStartDate": eff}

    def test_pick_payg_linux_windows_latest(self):
        from vmmig.pricing import pick
        items = [self.item("Standard_D2as_v6", 0.11), self.item("Standard_D2as_v6", 0.20, prod="Virtual Machines Dasv6 Series Windows"),
                 self.item("Standard_D2as_v6", 0.02, name="D2as v6 Spot"), self.item("Standard_D2as_v6", 0.03, name="D2as v6 Low Priority"),
                 self.item("Standard_D2as_v6", 0.09, eff="2020-01-01T00:00:00Z"), self.item("Standard_D2as_v6", 0.50, eff="2099-01-01T00:00:00Z")]
        self.assertEqual(pick(items, now="2026-12-09T00:00:00Z"), {"standard_d2as_v6": {"linux": 0.11, "windows": 0.20}})

    def test_batches_cache_and_unknown(self):
        from vmmig.pricing import BATCH, Prices
        calls = []

        def fetch(url):
            calls.append(url)
            return {"Items": [self.item("Standard_D2as_v6", 0.11)], "NextPageLink": None}
        p = Prices(fetch=fetch)
        sizes_ = ["Standard_D2as_v6"] + [f"Standard_X{i}" for i in range(BATCH)]
        got = p.get("West Europe", sizes_, "eur")
        self.assertEqual((got["Standard_D2as_v6"], got["Standard_X0"], len(calls)), ({"linux": 0.11}, None, 2))
        self.assertIn("armRegionName%20eq%20%27westeurope%27", calls[0]); self.assertIn("currencyCode='EUR'", calls[0])
        p.get("westeurope", ["Standard_D2as_v6", "bad'size"], "EUR")
        self.assertEqual(len(calls), 2)  # cached, injection-like names dropped
        with self.assertRaises(ValueError):
            p.get("westeurope", ["Standard_D2as_v6"], "XXX")


class TestPdfReport(unittest.TestCase):
    def test_build_pdf_all_verdicts_and_discovery(self):
        try:
            from vmmig import pdf_report
        except ImportError:
            self.skipTest("reportlab not installed")
        res = [rules.decide(facts(guest=WIN_OK), "Standard_D2ads_v6"),
               rules.decide(facts(os_type="Linux", guest=LNX_OK), "Standard_D2ads_v6"),
               rules.decide(facts(), "Standard_D2ads_v6"),
               rules.decide(facts(ephemeral_os=True), "Standard_D2ads_v6"),
               rules.decide(facts(), "Standard_Nope_v9")]
        rows = discover.build_report(ARG_VMS, ARG_DISKS, ARG_NICS, {SUB: "Prod"}, {})
        disc = {"rows": rows, "summary": discover.summarize(rows), "subscriptions": [SUB]}
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "r.pdf"
            data = pdf_report.build_pdf(res + [{"vm": "x"}], out, discovery=disc, meta={"source": "unit"})
            self.assertTrue(data.startswith(b"%PDF") and out.read_bytes() == data)
            self.assertGreater(data.count(b"/Type /Page"), 4)
            s = pdf_report.stats(pdf_report.normalize(res + [{"vm": "x"}]))
            self.assertEqual((s["total"], s["assessed"], s["status"]["NOT_ASSESSED"]), (6, 5, 1))
            self.assertEqual(sum(s["status"].values()), 6)

    def test_disk_effort_only_for_assessed_vms(self):
        try:
            from vmmig import pdf_report
        except ImportError:
            self.skipTest("reportlab not installed")
        base = {"resourceGroup": "rg", "subscriptionId": SUB, "osType": "Linux", "osDisk": {}, "location": "swedencentral",
                "size": "Standard_D2s_v3", "power": "PowerState/deallocated"}
        rows = discover.build_report([{**base, "id": VM_ID.replace("vm1", "a"), "name": "vm-a"},
                                      {**base, "id": VM_ID.replace("vm1", "b"), "name": "vm-b"}], [], [])
        self.assertTrue(all(r["modernize"] and r["disk_effort"] for r in rows))
        a = rules.decide(facts(os_type="Linux"), "Standard_D2ds_v7")
        ids = pdf_report._assessed_ids(pdf_report.normalize([{**a, "vm": "vm-a", "resource_group": "RG"}]))
        self.assertEqual([pdf_report._is_assessed(r, ids) for r in rows], [True, False])
        self.assertFalse(pdf_report._assessed_ids(pdf_report.normalize([{"vm": "vm-a", "resource_group": "rg"}])))


class TestVersion(unittest.TestCase):
    def test_parse(self):
        from vmmig import version
        self.assertIsNone(version.parse("$Format:%H|%cI$"))
        self.assertIsNone(version.parse(""))
        h = "5b7053d" + "0" * 33
        self.assertEqual(version.parse(f"{h}|2026-12-08T09:15:10+01:00\n"), (h, "2026-12-08T09:15:10+01:00"))
        info = version._info(h, "2026-12-08T09:15:10+01:00")
        self.assertEqual((info["short"], info["date"]), ("5b7053d", "2026-12-08 09:15"))
        self.assertTrue(info["url"].endswith("/commit/" + h))


class TestWeb(unittest.TestCase):
    def test_flow(self):
        import webapp
        st = webapp.State()
        with tempfile.TemporaryDirectory() as d:
            st.settings["workdir"] = d
            app = webapp.create_app(st, token="T")
            c = app.test_client()
            page = c.get("/").data
            self.assertIn(b"NOT VALIDATED FOR PRODUCTION", page)
            self.assertIn(b'id="build">commit ', page)
            self.assertEqual(c.post("/api/upload", headers={"X-VMMIG-Token": "T"}).status_code, 409)
            self.assertEqual(c.post("/api/ack", json={"phrase": "I UNDERSTAND"}).status_code, 403)
            self.assertEqual(c.post("/api/ack", json={"phrase": "x"}, headers={"X-VMMIG-Token": "T"}).status_code, 400)
            self.assertTrue(c.post("/api/ack", json={"phrase": "I UNDERSTAND"}, headers={"X-VMMIG-Token": "T"}).json["ok"])
            if Path(XLSX).exists():
                with open(XLSX, "rb") as fh:
                    r = c.post("/api/upload", data={"file": (io.BytesIO(fh.read()), "t.xlsx")}, headers={"X-VMMIG-Token": "T"},
                               content_type="multipart/form-data")
                self.assertEqual(r.json["count"], 152)
                s = c.get("/api/state", headers={"X-VMMIG-Token": "T"}).json
                k = s["rows"][0]["key"]
                r = c.post("/api/assess", json={"targets": {k: ""}}, headers={"X-VMMIG-Token": "T"}).json
                self.assertTrue(r["errors"])
                r = c.post("/api/assess", json={"targets": {k: s["rows"][0]["candidates"][0]["size"]}}, headers={"X-VMMIG-Token": "T"}).json
                st.pool_assess.shutdown(wait=True)
                s = c.get("/api/state", headers={"X-VMMIG-Token": "T"}).json
                self.assertIsNotNone(s["rows"][0]["assessment"])
                r = c.post("/api/migrate", json={"keys": [k], "confirm": s["rows"][0]["name"]}, headers={"X-VMMIG-Token": "T"})
                self.assertEqual(r.status_code, 400)  # offline mode / not GO

    def test_previous_runs_reattached_after_restart(self):
        import webapp
        st = webapp.State()
        with tempfile.TemporaryDirectory() as d:
            st.settings["workdir"] = d
            vd = Path(d) / SUB / "rg1" / "vmA"
            vd.mkdir(parents=True)
            (vd / "state.json").write_text(json.dumps({"vm": "vmA", "rg": "RG1", "sub": SUB, "status": "failed", "done": ["snapshot"]}))
            c = webapp.create_app(st, token="T").test_client()
            H = {"X-VMMIG-Token": "T"}
            c.post("/api/ack", json={"phrase": "I UNDERSTAND"}, headers=H)
            csv = f"/subscriptions/{SUB}/resourceGroups/RG1/providers/Microsoft.Compute/virtualMachines/vmA,D4ads_v6\n".encode()
            c.post("/api/upload", data={"file": (io.BytesIO(csv), "ids.csv")}, headers=H, content_type="multipart/form-data")
            row = c.get("/api/state", headers=H).json["rows"][0]
            self.assertEqual(row["run"]["status"], "failed")
            self.assertEqual(Path(row["run"]["dir"]), vd)
            # a failed run that completed no step (e.g. DNS failure at precheck) is not resurfaced
            (vd / "state.json").write_text(json.dumps({"vm": "vmA", "status": "failed", "done": []}))
            st.runs.clear()
            c.post("/api/upload", data={"file": (io.BytesIO(csv), "ids.csv")}, headers=H, content_type="multipart/form-data")
            self.assertIsNone(c.get("/api/state", headers=H).json["rows"][0]["run"])


    def test_console_log(self):
        from unittest import mock

        import webapp
        self.assertEqual(webapp.classify("[read] az vm show -g rg"), ("INFO", "cmd"))
        self.assertEqual(webapp.classify("   -> ERROR rc=1 boom")[0], "ERROR")
        self.assertEqual(webapp.classify("WARNING: quota low")[0], "WARN")
        self.assertEqual(webapp.classify("   -> failed rc=3 (handled by the caller): not found")[0], "WARN")
        self.assertEqual(webapp.classify("disk copied"), ("INFO", ""))
        st = webapp.State()
        st.acknowledged = True
        H = {"X-VMMIG-Token": "T"}

        def failing(self_, subs, check_skus, echo):
            echo("[read] az graph query -q x")
            raise RuntimeError("tenant unreachable")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(webapp.Context, "discover", failing):
            st.settings["workdir"] = d
            app = webapp.create_app(st, token="T")

            @app.get("/api/boom")
            def boom():
                raise ValueError("kaboom")
            c = app.test_client()
            self.assertTrue(c.post("/api/discover", json={"subscriptions": [SUB]}, headers=H).json["ok"])
            st.pool_assess.shutdown(wait=True)
            r = c.get("/api/boom", headers=H)
            self.assertEqual((r.status_code, r.json["ok"]), (500, False))
            c.post("/api/discover", json={"subscriptions": []}, headers=H)  # ok=False 400 response
            ev = c.get("/api/log?since=0", headers=H).json
            msgs = [(e["level"], e["kind"], e["msg"]) for e in ev["events"]]
            self.assertIn(("INFO", "cmd", "[read] az graph query -q x"), msgs)
            self.assertTrue(any(lv == "ERROR" and "tenant unreachable" in m and "Traceback" in m for lv, _, m in msgs))
            self.assertTrue(any(lv == "ERROR" and "kaboom" in m and "Traceback" in m for lv, _, m in msgs))
            self.assertTrue(any(lv == "WARN" and m.startswith("POST /api/discover -> HTTP 400") for lv, _, m in msgs))
            self.assertEqual(c.get(f"/api/log?since={ev['last']}", headers=H).json["events"], [])
            t = c.get("/api/log.txt", headers=H)
            self.assertIn("attachment", t.headers["Content-Disposition"])
            self.assertIn("ValueError: kaboom", t.data.decode())


class AzRetryTests(unittest.TestCase):
    def _run(self, stderrs, mutating):
        from unittest import mock
        from vmmig import azcli
        az = azcli.Az(dry_run=False, echo=None)
        az.retry_delays = (0, 0, 0)
        results = [mock.Mock(returncode=1 if e else 0, stdout="{}", stderr=e or "") for e in stderrs]
        with mock.patch.object(azcli.subprocess, "run", side_effect=results) as run, mock.patch.object(azcli.time, "sleep"):
            try:
                az("vm", "show", mutating=mutating)
                ok = True
            except azcli.AzError:
                ok = False
        return ok, run.call_count

    DNS = "ERROR: Failed to resolve 'management.azure.com' ([Errno -3] Temporary failure in name resolution)"
    RESET = "ERROR: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))"

    def test_read_retried_after_dns_error(self):
        self.assertEqual(self._run([self.DNS, self.DNS, None], mutating=False), (True, 3))

    def test_change_retried_only_before_connection(self):
        self.assertEqual(self._run([self.DNS, None], mutating=True), (True, 2))
        self.assertEqual(self._run([self.RESET, None], mutating=True), (False, 1))
        self.assertEqual(self._run([self.RESET, None], mutating=False), (True, 2))

    def test_azure_error_not_retried_and_gives_up(self):
        self.assertEqual(self._run(["ERROR: (ResourceNotFound) not found", None], mutating=False), (False, 1))
        self.assertEqual(self._run([self.DNS] * 4, mutating=False), (False, 4))


    def test_discovery_endpoints(self):
        from unittest import mock

        import webapp
        st = webapp.State()
        st.acknowledged = True
        H = {"X-VMMIG-Token": "T"}
        subs = [{"id": SUB, "name": "Prod", "state": "Enabled", "tenant": "t", "default": True}]
        queries = {discover.Q_VMS: ARG_VMS, discover.Q_DISKS: ARG_DISKS, discover.Q_NICS: ARG_NICS}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(discover, "list_subscriptions", return_value=subs), \
                mock.patch.object(discover, "arg_query", side_effect=lambda az, q, s: queries[q]):
            st.settings["workdir"] = d
            c = webapp.create_app(st, token="T").test_client()
            self.assertEqual(c.get("/api/subscriptions", headers=H).json["subscriptions"][0]["name"], "Prod")
            self.assertEqual(c.post("/api/discover", json={"subscriptions": []}, headers=H).status_code, 400)
            self.assertEqual(c.post("/api/discovery/load", json={}, headers=H).status_code, 400)
            self.assertTrue(c.post("/api/discover", json={"subscriptions": [SUB]}, headers=H).json["ok"])
            st.pool_assess.shutdown(wait=True)
            disc = c.get("/api/discovery", headers=H).json["discovery"]
            self.assertEqual((disc["status"], disc["result"]["summary"]["impacted"]), ("done", 1))
            csv_ = c.get("/api/discovery.csv?impacted=1", headers=H).data.decode()
            self.assertEqual(len(csv_.strip().splitlines()), 2)
            self.assertEqual(c.post("/api/discovery/load", json={}, headers=H).json["count"], 1)
            s = c.get("/api/state", headers=H).json
            self.assertEqual((s["filename"], s["rows"][0]["name"], s["rows"][0]["candidates"][0]["short"]),
                             ("tenant discovery", "vm1", "D4ds_v7"))
            self.assertTrue(s["rows"][0]["resource_id"])  # the UI joins table 3 to the discovery rows on it
            self.assertEqual((s["rows"][0]["location"], s["rows"][0]["price_impact"]["codes"], s["rows"][0]["eol"]["date"]),
                             ("westeurope", ["LEGACY_V1V2"], "2028-05-01"))  # table 3 region / price / EOL columns
            self.assertEqual(c.post("/api/discovery/load", json={"only_impacted": False}, headers=H).json["count"], 2)
            vm2 = ARG_VMS[1]["id"]
            self.assertEqual(c.post("/api/discovery/load", json={"ids": [vm2]}, headers=H).json["count"], 1)
            self.assertEqual(s["rows"][0]["os_type"], "Windows")  # selects the Windows PAYG price in the UI
            with mock.patch.object(st.prices, "get", return_value={"Standard_D4ds_v7": {"linux": 0.2, "windows": 0.3}}) as pg:
                r = c.get("/api/prices?region=westeurope&currency=EUR&sizes=D4ds_v7", headers=H).json
                self.assertEqual((r["ok"], r["prices"]["Standard_D4ds_v7"]["windows"]), (True, 0.3))
                pg.assert_called_with("westeurope", ["Standard_D4ds_v7"], "EUR")
                inc = c.get("/api/prices?region=westeurope&sizes=D4ds_v7,D2ads_v6,D2_v2", headers=H).json["increase_2027"]
                self.assertEqual((inc["Standard_D4ds_v7"], inc["Standard_D2ads_v6"], inc["Standard_D2_v2"]),
                                 ({"pct": None, "legacy": False}, {"pct": 9, "legacy": False}, {"pct": None, "legacy": True}))
            with mock.patch.object(st.prices, "get", side_effect=OSError("offline")):
                self.assertEqual(c.get("/api/prices?region=westeurope&sizes=D4ds_v7", headers=H).status_code, 502)
            self.assertEqual(c.get("/api/prices?region=westeurope", headers=H).status_code, 400)
            self.assertEqual(c.get("/api/report.pdf", headers=H).status_code, 400)  # nothing assessed yet
            st.assess[st.order[0]] = rules.decide(facts(guest=WIN_OK), "Standard_D2ads_v6")
            r = c.get("/api/report.pdf", headers=H)
            self.assertEqual((r.status_code, r.mimetype, r.data[:4]), (200, "application/pdf", b"%PDF"))


if __name__ == "__main__":
    unittest.main()
