"""VM size catalogue, name parsing and alternative-size suggestions.

The built-in catalogue is used offline (dry-run, unit tests, web UI preview).
In live mode the values are overridden by `az vm list-skus` for the region,
which is the source of truth (availability, restrictions, capabilities).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

NAME_RE = re.compile(r"^(?:Standard_)?([A-Z]+)(\d+)(-\d+)?([a-z]*)(?:_v(\d+))?$")


@dataclass(frozen=True)
class SizeSpec:
    name: str
    vcpu: int
    mem_gb: float
    temp_gb: int  # 0 = no local temp disk
    gens: tuple = ("V1", "V2")
    controllers: tuple = ("SCSI",)
    max_nics: int = 2
    max_data_disks: int = 4
    premium_io: bool = True
    accel_net: bool = True
    trusted_launch: bool = True
    source: str = "builtin"  # builtin | azure
    available: bool = True  # live: offered in region and not restricted
    zones: tuple = field(default_factory=tuple)
    restriction: str = ""
    nvme_temp: bool = False  # temp disk is a raw local NVMe disk (v6/v7 'd'), not a SCSI "resource disk"

    @property
    def nvme_only(self) -> bool:
        return tuple(self.controllers) == ("NVMe",)

    @property
    def resource_disk(self) -> bool:
        """SCSI resource disk (MaxResourceVolumeMB > 0). Windows can only be resized in place
        between two sizes of the same class; v6/v7 NVMe temp disks do NOT count as resource disks."""
        return bool(self.temp_gb) and not self.nvme_temp

    @property
    def gen1_ok(self) -> bool:
        return "V1" in self.gens


def norm(name: str | None) -> str | None:
    """Return 'Standard_X' or None for empty / #N/A cells."""
    if name is None:
        return None
    s = str(name).strip()
    if not s or s.upper() in ("NONE", "#N/A", "N/A", "NA", "-"):
        return None
    s = s.replace(" ", "")
    if not s.startswith("Standard_"):
        s = "Standard_" + s
    return s if NAME_RE.match(s) else None


def parse(name: str):
    m = NAME_RE.match(name or "")
    if not m:
        return None
    fam, num, constrained, feat, ver = m.groups()
    return {"family": fam, "num": int(num), "constrained": constrained or "",
            "feat": feat or "", "ver": int(ver) if ver else 1}


def short(name: str) -> str:
    return name.replace("Standard_", "") if name else name


# --------------------------------------------------------------------------- catalogue
_C: dict[str, SizeSpec] = {}


def _add(name, vcpu, mem, temp, **kw):
    n = "Standard_" + name
    _C[n] = SizeSpec(n, vcpu, mem, temp, **kw)


# Legacy sizes found in the inventory (temp disk sizes in GB as shown in the portal)
for n, v, m, t, d, nic in [("B1s", 1, 1, 4, 2, 2), ("B1ms", 1, 2, 4, 2, 2), ("B2s", 2, 4, 8, 4, 3),
                           ("B2ms", 2, 8, 16, 4, 3), ("B4ms", 4, 16, 32, 8, 4), ("B8ms", 8, 32, 64, 16, 4),
                           ("B12ms", 12, 48, 96, 16, 6), ("B16ms", 16, 64, 128, 32, 8), ("B20ms", 20, 80, 160, 32, 8)]:
    _add(n, v, m, t, max_data_disks=d, max_nics=nic, accel_net=False)
for n, v, m, t, d, nic in [("A1_v2", 1, 2, 10, 2, 2), ("A2_v2", 2, 4, 20, 4, 2), ("A4_v2", 4, 8, 40, 8, 4),
                           ("A8_v2", 8, 16, 80, 16, 8), ("A2m_v2", 2, 16, 20, 4, 2), ("A4m_v2", 4, 32, 40, 8, 4),
                           ("A8m_v2", 8, 64, 80, 16, 8)]:
    _add(n, v, m, t, max_data_disks=d, max_nics=nic, premium_io=False, accel_net=False,
         gens=("V1",), trusted_launch=False)
for n, v, m, t, d, nic in [("DS1_v2", 1, 3.5, 7, 4, 2), ("DS2_v2", 2, 7, 14, 8, 2), ("DS3_v2", 4, 14, 28, 16, 4),
                           ("DS4_v2", 8, 28, 56, 32, 8), ("DS5_v2", 16, 56, 112, 64, 8), ("DS11_v2", 2, 14, 28, 8, 2),
                           ("DS12_v2", 4, 28, 56, 16, 4), ("DS13_v2", 8, 56, 112, 32, 8),
                           ("DS14_v2", 16, 112, 224, 64, 8)]:
    _add(n, v, m, t, max_data_disks=d, max_nics=nic, accel_net=v > 1)
for n, v, m, t, d, nic in [("D1_v2", 1, 3.5, 50, 4, 2), ("D2_v2", 2, 7, 100, 8, 2), ("D3_v2", 4, 14, 200, 16, 4),
                           ("D4_v2", 8, 28, 400, 32, 8), ("D11_v2", 2, 14, 100, 8, 2), ("D12_v2", 4, 28, 200, 16, 4)]:
    _add(n, v, m, t, max_data_disks=d, max_nics=nic, premium_io=False, accel_net=v > 1)
for n, v, m, t, d, nic in [("F2s_v2", 2, 4, 16, 4, 2), ("F4s_v2", 4, 8, 32, 8, 2), ("F8s_v2", 8, 16, 64, 16, 4),
                           ("F16s_v2", 16, 32, 128, 32, 4), ("F32s_v2", 32, 64, 256, 32, 8),
                           ("F48s_v2", 48, 96, 384, 32, 8), ("F64s_v2", 64, 128, 512, 32, 8)]:
    _add(n, v, m, t, max_data_disks=d, max_nics=nic)

_V5_DISKS = {2: (4, 2), 4: (8, 2), 8: (16, 4), 16: (32, 8), 32: (32, 8), 48: (32, 8), 64: (32, 8)}
_V5_TEMP = {2: 75, 4: 150, 8: 300, 16: 600, 32: 1200, 48: 1800, 64: 2400}
for v, (d, nic) in _V5_DISKS.items():
    for fam, ratio in (("D", 4), ("E", 8)):
        for a in ("", "a"):
            for dd in ("", "d"):
                _add(f"{fam}{v}{a}{dd}s_v5", v, v * ratio, _V5_TEMP[v] if dd else 0,
                     max_data_disks=d, max_nics=nic)
    for dd in ("", "d"):  # Intel low-memory v5 only (no AMD Dals_v5)
        _add(f"D{v}l{dd}s_v5", v, v * 2, _V5_TEMP[v] if dd else 0, max_data_disks=d, max_nics=nic)

_V6_DISKS = {2: (8, 2), 4: (12, 2), 8: (24, 4), 16: (48, 8), 32: (64, 8), 48: (64, 8), 64: (64, 8), 96: (64, 8)}
_V6_TEMP = {2: 110, 4: 220, 8: 440, 16: 880, 32: 1760, 48: 2640, 64: 3520, 96: 5280}
for ver in (6, 7):
    for v, (d, nic) in _V6_DISKS.items():
        kinds = [("D", "", 4), ("D", "l", 2), ("E", "", 8)]
        for fam, l, ratio in kinds:
            for a in ("", "a"):
                for dd in ("", "d"):
                    _add(f"{fam}{v}{a}{l}{dd}s_v{ver}", v, v * ratio, _V6_TEMP[v] if dd else 0,
                         gens=("V2",), controllers=("NVMe",), max_data_disks=d, max_nics=nic, nvme_temp=bool(dd))
        for kind, ratio in (("als", 2), ("as", 4), ("ams", 8)):
            _add(f"F{v}{kind}_v{ver}", v, v * ratio, 0, gens=("V2",), controllers=("NVMe",),
                 max_data_disks=d, max_nics=nic)

for v, d, nic in [(2, 4, 2), (4, 8, 2), (8, 16, 2), (16, 32, 4), (32, 32, 4)]:
    for kind, ratio in (("s", 4), ("ls", 2), ("as", 4), ("als", 2)):
        _add(f"B{v}{kind}_v2", v, v * ratio, 0, max_data_disks=d, max_nics=nic)
_add("B2ts_v2", 2, 1, 0, max_data_disks=4, max_nics=2)
_add("B2ats_v2", 2, 1, 0, max_data_disks=4, max_nics=2)

CATALOG = _C


def get(name: str | None, live: dict | None = None) -> SizeSpec | None:
    n = norm(name)
    if not n:
        return None
    if live and n in live:
        return live[n]
    return CATALOG.get(n)


def generation_label(name: str) -> str:
    p = parse(norm(name) or "")
    if not p:
        return "?"
    if p["family"] in ("A", "B") and p["ver"] == 1:
        return "v1 (legacy)"
    return f"v{p['ver']}"


def is_modern(name: str) -> bool:
    p = parse(norm(name) or "")
    return bool(p) and p["ver"] >= 5 and not (p["family"] == "B" and p["ver"] < 2)


# --------------------------------------------------------------------------- transforms
def _rebuild(p, feat=None, ver=None, family=None, num=None):
    feat = p["feat"] if feat is None else feat
    ver = p["ver"] if ver is None else ver
    family = family or p["family"]
    num = p["num"] if num is None else num
    return f"Standard_{family}{num}{feat}_v{ver}"


def with_temp_disk(name: str, want: bool) -> str | None:
    """Return the twin of `name` with (want=True) or without a local temp disk."""
    n = norm(name)
    p = parse(n or "")
    if not p:
        return None
    feat = p["feat"]
    has = "d" in feat
    if has == want:
        return n
    if p["family"] == "B" and p["ver"] == 2:  # Bsv2 has no temp-disk variant
        if not want:
            return n
        spec = CATALOG.get(n)
        ratio = (spec.mem_gb / spec.vcpu) if spec else 4
        l = "l" if ratio <= 2 else ""
        a = "a" if "a" in feat else ""
        return f"Standard_D{p['num']}{a}{l}ds_v6"
    if p["family"] == "F" and p["ver"] >= 6:  # Falsv6 -> D-al-ds, Fasv6 -> D-a-ds, Famsv6 -> E-a-ds
        if not want:
            return n
        fam, l = {"als": ("D", "l"), "as": ("D", ""), "ams": ("E", "")}.get(feat, ("D", "l"))
        return f"Standard_{fam}{p['num']}a{l}ds_v{p['ver']}"
    if want:
        new = feat[:-1] + "ds" if feat.endswith("s") else feat + "d"
    else:
        new = feat.replace("d", "", 1)
    cand = _rebuild(p, feat=new)
    return cand


def swap_vendor(name: str) -> str | None:
    """Intel <-> AMD twin (adds / removes the 'a')."""
    n = norm(name)
    p = parse(n or "")
    if p and p["family"] == "F" and p["ver"] >= 6:
        # F v6 is AMD-only: the Intel twin with the same vCPU/RAM ratio is Dls / Ds / Es
        fam, feat = {"als": ("D", "ls"), "as": ("D", "s"), "ams": ("E", "s")}.get(p["feat"], ("D", "ls"))
        return f"Standard_{fam}{p['num']}{feat}_v{p['ver']}"
    if not p or p["family"] not in ("D", "E", "B"):
        return None
    feat = p["feat"]
    new = feat[1:] if feat.startswith("a") else "a" + feat
    cand = _rebuild(p, feat=new)
    if p["family"] in ("D",) and p["ver"] == 5 and "l" in new and new.startswith("a"):
        return None  # no AMD low-memory v5
    return cand


def v5_equivalent(name: str, want_temp: bool | None = None) -> str | None:
    """Gen1/SCSI-capable v5 size with the same vCPU and RAM ratio as a v6/v7 target."""
    n = norm(name)
    p = parse(n or "")
    if not p:
        return None
    spec = CATALOG.get(n)
    if p["family"] == "B" and p["ver"] == 2:
        out = n  # Bsv2 already supports Gen1 + SCSI
    elif p["family"] == "F" and p["ver"] >= 6:
        ratio = {"als": "l", "as": "", "ams": "E"}.get(p["feat"], "l")
        out = f"Standard_E{p['num']}s_v5" if ratio == "E" else f"Standard_D{p['num']}{ratio}s_v5"
    elif p["family"] in ("D", "E") and p["ver"] >= 5:
        feat = p["feat"]
        if "l" in feat:
            feat = feat.replace("a", "")  # Dlsv5 exists only on Intel
        out = _rebuild(p, feat=feat, ver=5)
    else:
        return None
    if want_temp is None:
        want_temp = bool(spec and spec.temp_gb)
    return with_temp_disk(out, want_temp) if want_temp is not None else out


def bigger(name: str) -> str | None:
    """Next vCPU step in the same family (used when NIC / data-disk limits are exceeded)."""
    n = norm(name)
    p = parse(n or "")
    if not p:
        return None
    steps = [2, 4, 8, 16, 32, 48, 64, 96]
    nxt = next((s for s in steps if s > p["num"]), None)
    if not nxt:
        return None
    cand = _rebuild(p, num=nxt) if p["ver"] > 1 else None
    return cand if cand in CATALOG else None


def spec_from_sku(sku: dict) -> SizeSpec | None:
    """Build a SizeSpec from one `az vm list-skus` item."""
    caps = {c["name"]: c["value"] for c in sku.get("capabilities") or []}
    name = sku.get("name")
    if not name or "vCPUs" not in caps:
        return None
    restr = [r for r in (sku.get("restrictions") or []) if r.get("reasonCode")]
    zones = []
    for li in sku.get("locationInfo") or []:
        zones += li.get("zones") or []
    return SizeSpec(
        name=name,
        vcpu=int(caps.get("vCPUs", 0)),
        mem_gb=float(caps.get("MemoryGB", 0)),
        temp_gb=int(max(int(caps.get("MaxResourceVolumeMB", 0) or 0), int(caps.get("NvmeDiskSizeInMiB", 0) or 0)) / 1024),
        gens=tuple(x.strip() for x in caps.get("HyperVGenerations", "V1").split(",")),
        controllers=tuple(x.strip() for x in caps.get("DiskControllerTypes", "SCSI").split(",")),
        max_nics=int(caps.get("MaxNetworkInterfaces", 2)),
        max_data_disks=int(caps.get("MaxDataDiskCount", 4)),
        premium_io=caps.get("PremiumIO", "False") == "True",
        accel_net=caps.get("AcceleratedNetworkingEnabled", "False") == "True",
        trusted_launch=caps.get("TrustedLaunchDisabled", "False") != "True",
        source="azure",
        available=not restr,
        zones=tuple(sorted(set(zones))),
        restriction="; ".join(f"{r.get('type')}:{r.get('reasonCode')}" for r in restr),
        nvme_temp=int(caps.get("MaxResourceVolumeMB", 0) or 0) == 0 and int(caps.get("NvmeDiskSizeInMiB", 0) or 0) > 0,
    )


def staging_size(current: str, want_temp: bool) -> str:
    """Intermediate size used when the current size cannot run Gen2 / Trusted Launch (e.g. Av2).

    A Gen1+Gen2, SCSI, Trusted-Launch-capable v5 size with the same temp-disk class, so the
    in-place resize is allowed (Windows forbids crossing the temp-disk class).
    """
    spec = CATALOG.get(norm(current))
    v = spec.vcpu if spec else 2
    v = next((s for s in (2, 4, 8, 16, 32, 48, 64) if s >= v), 64)
    ratio = (spec.mem_gb / spec.vcpu) if spec else 4
    l = "l" if ratio <= 2.5 else ""
    fam = "E" if ratio >= 7 else "D"
    if fam == "E":
        l = ""
    return f"Standard_{fam}{v}{l}{'d' if want_temp else ''}s_v5"


__all__ = ["SizeSpec", "CATALOG", "norm", "parse", "short", "get", "with_temp_disk", "swap_vendor",
           "v5_equivalent", "bigger", "spec_from_sku", "staging_size", "is_modern", "generation_label",
           "replace"]
