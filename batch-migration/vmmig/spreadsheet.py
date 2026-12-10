"""Load the VM list from the Capgemini / Microsoft spreadsheet (or any file with the same columns),
from a plain list of resource IDs, or from an Azure Resource Graph inventory of v1/v2 VMs."""
from __future__ import annotations

import csv
import re
from dataclasses import asdict, dataclass, field

from . import sizes

# header keyword -> field. Matching is case-insensitive "contains", first match wins.
HEADER_MAP = [
    ("st-app-name", "app"), ("app name", "app"),
    ("subscription", "subscription"),
    ("resource group", "resource_group"),
    ("resource id", "resource_id"), ("resourceid", "resource_id"),
    ("cpu peak", "cpu_peak"), ("memory peak", "mem_peak"),
    ("size (current)", "size"), ("current size", "size"), ("vm size", "size"),
    ("migration status", "migration_status"),
    ("temp disk", "temp_disk"),
    ("location", "location"), ("region", "location"),
    ("current model", "current_model"),
]
TARGET_COLUMNS = [
    ("target model intel", "CG Intel"), ("target model amd", "CG AMD"),
    ("ms intel w/o disk", "MS Intel w/o disk"), ("ms amd w/o disk", "MS AMD w/o disk"),
    ("ms reco w/o disk", "MS Reco w/o disk"), ("ms l2l +disk", "MS L2L +disk"),
    ("ms amd +disk", "MS AMD +disk"), ("target", "Target"),
]
SUB_GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
RID = re.compile(r"/subscriptions/([^/]+)/resourceGroups/([^/]+)/providers/Microsoft\.Compute/virtualMachines/([^/\s]+)", re.I)


@dataclass
class VmRow:
    key: str
    name: str
    resource_group: str
    subscription: str = ""  # name or id as given
    app: str = ""
    size: str | None = None  # Standard_X (current, as per the file)
    original_size: str | None = None
    cpu_peak: float | None = None
    mem_peak: float | None = None
    migration_status: str = ""
    temp_disk: str = ""
    location: str = ""
    resource_id: str = ""
    candidates: list = field(default_factory=list)  # [{"size": "Standard_..", "labels": [..]}]
    note: str = ""
    power: str = ""  # running / deallocated / stopped / ... (tenant discovery; refreshed by the assessment)
    os_type: str = ""  # Windows / Linux when known (tenant discovery) - selects the PAYG price

    def to_dict(self):
        return asdict(self)


def _num(v):
    try:
        return round(float(v), 1)
    except (TypeError, ValueError):
        return None


def _s(v):
    return "" if v is None else str(v).strip()


def _find_sheet(wb):
    for ws in wb.worksheets:
        hdr = [(_s(c.value)).lower() for c in next(ws.iter_rows(min_row=1, max_row=1))] if ws.max_row else []
        if any(h == "name" or h == "vm name" for h in hdr) and any("size" in h for h in hdr):
            return ws, hdr
    raise ValueError("No worksheet with a 'NAME' column and a 'SIZE' column was found")


def _map_headers(hdr, orig=None):
    col, targets = {}, []
    for i, h in enumerate(hdr):
        if h in ("name", "vm name", "vmname"):
            col.setdefault("name", i)
            continue
        for kw, label in TARGET_COLUMNS:
            if h.startswith(kw) or (kw != "target" and kw in h):
                if kw == "target" and orig and i < len(orig):  # generic "Target <label>" column (write_xlsx output)
                    label = orig[i][len(kw):].strip(" :-") or label
                targets.append((i, label))
                break
        else:
            for kw, f in HEADER_MAP:
                if kw in h and f not in col:
                    col[f] = i
                    break
    # 'Subscription' appears twice in the Capgemini file; keep the first one (column B)
    return col, targets


def suggest_targets(size: str | None) -> list:
    """Own mapping used when the input has no target columns (resource IDs / inventory)."""
    spec = sizes.get(size)
    if not spec:
        return []
    v = max(2, spec.vcpu)
    v = next((s for s in (2, 4, 8, 16, 32, 48, 64) if s >= v), 64)
    ratio = spec.mem_gb / spec.vcpu
    fam, l = ("E", "") if ratio >= 7 else ("D", "l" if ratio <= 2.5 else "")
    out = []
    for a in ("", "a"):
        for d in ("", "d"):
            if fam == "D" and l == "l" and a == "a":
                out.append((f"Standard_D{v}al{d}s_v6", "Auto AMD" + (" +disk" if d else "")))
            else:
                out.append((f"Standard_{fam}{v}{a}{l}{d}s_v6",
                            ("Auto AMD" if a else "Auto Intel") + (" +disk" if d else "")))
    v5 = sizes.v5_equivalent(out[1][0], want_temp=bool(spec.temp_gb))
    if v5:
        out.append((v5, "Auto v5 fallback (Gen1/SCSI)"))
    return out


def _merge_candidates(pairs):
    seen = {}
    for size, label in pairs:
        n = sizes.norm(size)
        if not n:
            continue
        seen.setdefault(n, []).append(label)
    return [{"size": k, "labels": v} for k, v in seen.items()]


def load_xlsx(path_or_file) -> list[VmRow]:
    import openpyxl

    wb = openpyxl.load_workbook(path_or_file, data_only=True, read_only=True)
    ws, hdr = _find_sheet(wb)
    col, tcols = _map_headers(hdr, [_s(c.value) for c in next(ws.iter_rows(min_row=1, max_row=1))])
    if "name" not in col:
        raise ValueError("Column NAME not found")
    rows = []
    for idx, r in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if idx > 100000:
            break
        get = lambda f: r[col[f]] if f in col and col[f] < len(r) else None  # noqa: E731
        name = _s(get("name"))
        if not name:
            continue
        rid = _s(get("resource_id"))
        m = RID.search(rid) if rid else None
        rg = m.group(2) if m else _s(get("resource_group"))
        sub = m.group(1) if m else _s(get("subscription"))
        size = sizes.norm(get("size"))
        orig = sizes.norm(get("current_model")) or size
        pairs = [(r[i], lbl) for i, lbl in tcols if i < len(r)]
        cands = _merge_candidates(pairs) or _merge_candidates(suggest_targets(size))
        row = VmRow(key=f"r{idx}", name=name, resource_group=rg, subscription=sub, app=_s(get("app")),
                    size=size, original_size=orig, cpu_peak=_num(get("cpu_peak")), mem_peak=_num(get("mem_peak")),
                    migration_status=_s(get("migration_status")), temp_disk=_s(get("temp_disk")),
                    location=_s(get("location")), resource_id=rid if m else "", candidates=cands)
        if row.migration_status.lower() == "migrated" or (size and sizes.is_modern(size)):
            row.note = f"Already on a current size ({sizes.short(size or '')}) - out of scope unless you choose otherwise"
        rows.append(row)
    wb.close()
    return rows


def load_resource_ids(path) -> list[VmRow]:
    """Text / CSV file with one VM resource ID per line (optional 2nd column = target size)."""
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for i, rec in enumerate(csv.reader(f), start=1):
            if not rec or not rec[0].strip() or rec[0].strip().startswith("#"):
                continue
            m = RID.search(rec[0].strip())
            if not m:
                continue
            tgt = sizes.norm(rec[1]) if len(rec) > 1 else None
            row = VmRow(key=f"l{i}", name=m.group(3), resource_group=m.group(2), subscription=m.group(1),
                        resource_id=m.group(0))
            row.candidates = _merge_candidates(([(tgt, "From file")] if tgt else []))
            rows.append(row)
    return rows


ARG_QUERY = r"""Resources
| where type =~ 'microsoft.compute/virtualmachines'
| extend size = tostring(properties.hardwareProfile.vmSize)
| where size matches regex @'^Standard_(A\d+m?_v2|B\d+m?s|B\d+ms|B1ls|D\d+_v2|DS\d+_v2|D\d+_v3|D\d+s_v3|E\d+_v3|E\d+s_v3|F\d+s?|F\d+s_v2|D\d+|DS\d+)$'
| project id, name, resourceGroup, subscriptionId, location, size,
          app = tostring(tags['ST-APP-NAME']), os = tostring(properties.storageProfile.osDisk.osType)"""


def from_inventory(records: list[dict]) -> list[VmRow]:
    rows = []
    for i, r in enumerate(records, start=1):
        size = sizes.norm(r.get("size"))
        row = VmRow(key=f"g{i}", name=r["name"], resource_group=r["resourceGroup"], subscription=r["subscriptionId"],
                    app=r.get("app") or "", size=size, original_size=size, location=r.get("location", ""),
                    resource_id=r["id"])
        row.candidates = _merge_candidates(suggest_targets(size))
        rows.append(row)
    return rows


def is_guid(s: str) -> bool:
    return bool(SUB_GUID.fullmatch(s or ""))


def load_any(path, filename: str | None = None) -> list[VmRow]:
    """Dispatch on the extension: .xlsx/.xlsm -> spreadsheet, .csv/.txt -> resource IDs."""
    fn = (filename or str(path)).lower()
    if fn.endswith((".csv", ".txt")):
        return load_resource_ids(path)
    return load_xlsx(path)


def write_xlsx(rows: list[VmRow], path):
    """Write rows in a format that load_xlsx() reads back (used by the 'inventory' command)."""
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "List of VM (with targets)"
    labels = []
    for r in rows:
        for c in r.candidates:
            for lb in c["labels"]:
                if lb not in labels:
                    labels.append(lb)
    ws.append(["ST-APP-NAME", "SUBSCRIPTION", "Resource Group", "NAME", "SIZE (current)", "Location", "Resource ID",
               "Migration Status", "Temp Disk Present"] + [f"Target {lb}" for lb in labels])
    for r in rows:
        by_label = {lb: c["size"] for c in r.candidates for lb in c["labels"]}
        spec = sizes.get(r.size)
        temp = ("Yes - %dGB" % spec.temp_gb if spec.temp_gb else "No") if spec else ""
        ws.append([r.app, r.subscription, r.resource_group, r.name, sizes.short(r.size or ""), r.location,
                   r.resource_id, r.migration_status, temp] + [sizes.short(by_label.get(lb, "") or "") for lb in labels])
    wb.save(path)
