#!/usr/bin/env python3
"""vmmig CLI - assess / migrate / roll back legacy Azure VM sizes (v1/v2 -> v6/v7, v5 fallback).

!!! WARNING - NOT VALIDATED FOR PRODUCTION !!!
Provided AS-IS to help the migration team. Review, test on non-production VMs and validate before any production use.

Examples
  python vmmig_cli.py assess  --file Target_Models.xlsx            # interactive: VMs + target per VM
  python vmmig_cli.py assess  --file Target_Models.xlsx --vm azubl00003 --target-label "CG AMD"
  python vmmig_cli.py migrate --file Target_Models.xlsx --vm azubl00003 --target D4ads_v6 --execute
  python vmmig_cli.py rollback --vm-dir vmmig-runs/<sub>/<rg>/<vm>
  python vmmig_cli.py inventory --out legacy_vms.xlsx               # Resource Graph -> spreadsheet (same format)
  python vmmig_cli.py discover --all-subscriptions --out discovery.csv   # tenant scan: price impact, targets, NICs, disks
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from vmmig import discover, rules, sizes, spreadsheet, warning  # noqa: E402
from vmmig.azcli import Az  # noqa: E402
from vmmig.service import Context  # noqa: E402

C = {"GO": "\033[1;32m", "ACTION_REQUIRED": "\033[1;33m", "NOT_FEASIBLE": "\033[1;31m", "INCOMPLETE": "\033[1;35m",
     "OUT_OF_SCOPE": "\033[2m"}
R = "\033[0m"


def ask(q, default=None, input_fn=input):
    sfx = f" [{default}]" if default not in (None, "") else ""
    try:
        a = input_fn(f"{q}{sfx}: ").strip()
    except EOFError:
        a = ""
    return a or (default if default is not None else "")


def yes(q, default=False, input_fn=input):
    a = ask(q + (" (Y/n)" if default else " (y/N)"), "", input_fn).lower()
    return default if not a else a in ("y", "yes", "o", "oui")


# --------------------------------------------------------------------------- environment
def ensure_login(args, input_fn=input):
    """Ask for the tenant and make sure `az` is logged into it."""
    acc = Az(dry_run=True, echo=None).try_("account", "show", default=None)
    tenant = args.tenant or ask("Microsoft Entra tenant ID (GUID) of the customer environment",
                                (acc or {}).get("tenantId", ""), input_fn)
    if not spreadsheet.is_guid(tenant):
        sys.exit("A valid tenant ID (GUID) is required.")
    if not acc or acc.get("tenantId", "").lower() != tenant.lower():
        print(f"Logging in to tenant {tenant} (az login --tenant)...")
        rc = subprocess.call([Az().exe, "login", "--tenant", tenant, "--only-show-errors", "-o", "none"])
        if rc:
            sys.exit("az login failed")
        acc = Az(dry_run=True, echo=None).try_("account", "show", default=None)
    print(f"Signed in as {acc['user']['name']} - tenant {tenant}")
    return tenant


def load_rows(args, input_fn=input):
    path = args.file or ask("Path of the spreadsheet (.xlsx, same format as Target_Models...) or resource-ID list (.csv/.txt)",
                            "", input_fn)
    if not path or not Path(path).exists():
        sys.exit(f"File not found: {path}")
    rows = spreadsheet.load_any(path)
    print(f"{len(rows)} VMs loaded from {path}")
    return rows


def select_rows(rows, args, input_fn=input):
    if args.vm:
        want = {v.lower() for v in args.vm}
        sel = [r for r in rows if r.name.lower() in want]
        missing = want - {r.name.lower() for r in sel}
        if missing:
            print("Not in the file: " + ", ".join(sorted(missing)))
        return sel
    if args.all:
        return [r for r in rows if not r.note]
    for i, r in enumerate(rows, 1):
        print(f"{i:4}  {r.name:<28} {sizes.short(r.size or '?'):<12} {r.subscription:<22} {r.resource_group:<34} {r.note[:40]}")
    a = ask("VMs to process: numbers/ranges (e.g. 1-5,9), names, or 'all' (excludes already migrated)", "", input_fn)
    if a.lower() == "all":
        return [r for r in rows if not r.note]
    sel = []
    for part in [p.strip() for p in a.split(",") if p.strip()]:
        if "-" in part and all(x.isdigit() for x in part.split("-", 1)):
            lo, hi = map(int, part.split("-", 1))
            sel += rows[lo - 1:hi]
        elif part.isdigit():
            sel.append(rows[int(part) - 1])
        else:
            sel += [r for r in rows if r.name.lower() == part.lower()]
    return sel


def choose_target(r, args, input_fn=input):
    cands = r.candidates
    if args.target:
        return sizes.norm(args.target)
    if args.target_label:
        for c in cands:
            if any(args.target_label.lower() == lb.lower() for lb in c["labels"]):
                return c["size"]
        print(f"  {r.name}: no candidate with label '{args.target_label}'")
    if getattr(args, "non_interactive", False):
        if len(cands) == 1:
            return cands[0]["size"]
        print(f"  {r.name}: {len(cands)} candidate targets - use --target or --target-label in non-interactive mode")
        return None
    peaks = ", ".join(f"{k} peak {v}%" for k, v in (("CPU", r.cpu_peak), ("memory", r.mem_peak)) if v not in (None, ""))
    print(f"\n{r.name}  current {sizes.short(r.size or '?')}" + (f"  ({peaks})" if peaks else ""))
    for i, c in enumerate(cands, 1):
        s = sizes.get(c["size"])
        desc = f"{s.vcpu} vCPU / {s.mem_gb:g} GiB / temp {s.temp_gb or 0} GiB / {sizes.generation_label(c['size'])}" if s else "?"
        print(f"   {i}. {sizes.short(c['size']):<16} {desc:<48} <- {', '.join(c['labels'])}")
    a = ask("   Target: number, or another size name, or Enter to skip", "", input_fn)
    if not a:
        return None
    if a.isdigit() and 1 <= int(a) <= len(cands):
        return cands[int(a) - 1]["size"]
    return sizes.norm(a)


def build_context(args, input_fn=input):
    tenant = None if args.offline else ensure_login(args, input_fn)
    overrides = {}
    for kv in args.sub_map or []:
        k, _, v = kv.partition("=")
        overrides[k] = v
    ctx = Context(workdir=args.workdir, dry_run=not getattr(args, "execute", False), offline=args.offline,
                  tenant_id=tenant, sub_overrides=overrides, rg_override=args.rg,
                  snapshot_rg=getattr(args, "snapshot_rg", None), snapshot_sku=getattr(args, "snapshot_sku", "Standard_LRS"),
                  restore_point=getattr(args, "restore_point", False))
    if not args.offline:
        unresolved = sorted({r for r in getattr(args, "_subs", []) if r and not ctx.resolver.resolve(r)})
        for s in unresolved:
            v = ask(f"Subscription '{s}' not found in tenant - enter its subscription ID (Enter = resolve VMs by name via Resource Graph)",
                    "", input_fn)
            if v:
                ctx.resolver.map[s.lower()] = v
    return ctx


def print_assessment(a):
    st = a["status"]
    print(f"\n{C.get(st, '')}[{st}]{R} {a.get('vm')}  {sizes.short(a.get('current_size') or '?')} -> {sizes.short(a.get('target') or '?')}"
          f"  path={a.get('path')}" + ("  (PROVISIONAL - offline)" if a.get("provisional") else ""))
    for k, tag in (("blockers", "BLOCKER"), ("actions", "ACTION"), ("incomplete", "MISSING"), ("warnings", "warn"), ("info", "info")):
        for i in a.get(k) or []:
            print(f"   {tag:<8} {i['code']}: {i['message']}")
    if a.get("alternative"):
        print(f"   => suggested alternative: {sizes.short(a['alternative'])} ({a.get('alternative_reason')})")
    if a.get("plan") and st in ("GO", "ACTION_REQUIRED"):
        print("   plan: " + " > ".join(s["id"] for s in a["plan"]))


def write_report(workdir, results):
    p = Path(workdir) / "assessment_report.csv"
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["VM", "Subscription", "Resource group", "Current", "Target", "Status", "Path", "OS", "Generation",
                    "Blockers", "Actions", "Missing", "Warnings", "Alternative", "Alternative reason",
                    "Price impact Feb-2027", "Price impact details", "End of life (current)", "End of life (target)"])
        for a in results:
            os_ = a.get("os") or {}
            w.writerow([a.get("vm"), a.get("subscription_id"), a.get("resource_group"), a.get("current_size"), a.get("target"),
                        a["status"], a.get("path"), f"{os_.get('family')} {os_.get('version')}", a.get("generation"),
                        " | ".join(i["message"] for i in a.get("blockers") or []),
                        " | ".join(i["message"] for i in a.get("actions") or []),
                        " | ".join(i["message"] for i in a.get("incomplete") or []),
                        " | ".join(i["message"] for i in a.get("warnings") or []),
                        a.get("alternative"), a.get("alternative_reason"),
                        "+".join((a.get("price_impact") or {}).get("codes") or []), (a.get("price_impact") or {}).get("summary"),
                        ((a.get("end_of_life") or {}).get("current") or {}).get("date"),
                        ((a.get("end_of_life") or {}).get("target") or {}).get("date")])
    (Path(workdir) / "assessment_report.json").write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    print(f"\nReport: {p}")
    try:
        from vmmig import pdf_report
    except ImportError:
        print("   (PDF report skipped: pip install reportlab)")
        return
    pdf = Path(workdir) / "assessment_report.pdf"
    pdf_report.build_pdf(results, pdf, meta={"source": str(workdir)})
    print(f"PDF report: {pdf}")


# --------------------------------------------------------------------------- commands
def cmd_assess(args, migrate=False, input_fn=input):
    rows = load_rows(args, input_fn)
    sel = select_rows(rows, args, input_fn)
    if not sel:
        sys.exit("No VM selected.")
    args._subs = [r.subscription for r in sel]
    ctx = build_context(args, input_fn)
    if migrate and ctx.dry_run:
        print(f"{warning.BOLD_RED}DRY-RUN: no change will be made (add --execute to really migrate).{R}")
    plan = [(r, choose_target(r, args, input_fn)) for r in sel]
    results = []
    for r, t in plan:
        if not t:
            print(f"{r.name}: skipped (no target)")
            continue
        print(f"\n--- assessing {r.name} -> {sizes.short(t)} ...")
        a = ctx.assess(r.to_dict(), t)
        print_assessment(a)
        if (a["status"] != rules.GO and a.get("alternative") and not args.non_interactive
                and yes(f"   Assess the suggested alternative {sizes.short(a['alternative'])} instead?", False, input_fn)):
            a = ctx.assess(r.to_dict(), a["alternative"])
            print_assessment(a)
        results.append((r, a))
    write_report(ctx.workdir, [a for _, a in results])
    if not migrate:
        return results
    go = [(r, a) for r, a in results if a["status"] == rules.GO]
    print(f"\n{len(go)}/{len(results)} VM(s) are GO for migration.")
    if not go:
        return results
    out = []
    for r, a in go:
        print("\n" + "=" * 100)
        print_assessment(a)
        if not args.yes_per_vm and not yes(f"Migrate {r.name} to {sizes.short(a['target'])} now ({'DRY-RUN' if ctx.dry_run else 'REAL CHANGES - downtime'})?",
                                           False, input_fn):
            continue
        if not ctx.dry_run and not args.yes_per_vm:
            if ask(f"Type the VM name '{r.name}' to confirm", "", input_fn) != r.name:
                print("Name does not match - skipped.")
                continue
        st = ctx.migrate(r.to_dict(), a, ask=lambda q: args.yes_per_vm or ctx.dry_run or yes(q, False, input_fn))
        print(f"   -> {st['status']}  {st.get('error') or ''}  {st.get('rollback_hint') or ''}\n   folder: {st.get('dir')}")
        out.append(st)
    return out


def cmd_rollback(args, input_fn=input):
    d = args.vm_dir
    if not d:
        sys.exit("--vm-dir <workdir>/<subscription>/<rg>/<vm> is required")
    p = Path(d)
    if not (p / "vm.json").exists():
        sys.exit(f"{d}: no vm.json - nothing to roll back")
    print((p / "ROLLBACK.md").read_text(encoding="utf-8") if (p / "ROLLBACK.md").exists() else "")
    ensure_login(args, input_fn)
    from vmmig.migrate import rollback
    dry = not args.execute
    if not dry and ask(f"Type the VM name '{p.name}' to confirm the rollback", "", input_fn) != p.name:
        sys.exit("Name does not match - nothing done.")
    st = rollback(Az(dry_run=dry), str(p), args.mode, args.restore_data)
    print(f"Rollback {'(DRY-RUN) ' if dry else ''}finished: {st.get('status')}")


def cmd_inventory(args, input_fn=input):
    ensure_login(args, input_fn)
    az = Az(dry_run=True)
    recs, skip = [], None
    while True:
        extra = ["--skip-token", skip] if skip else []
        res = az("graph", "query", "-q", spreadsheet.ARG_QUERY, "--first", "1000", *extra) or {}
        recs += res.get("data") or []
        skip = res.get("skip_token") or res.get("skipToken")
        if not skip:
            break
    rows = spreadsheet.from_inventory(recs)
    spreadsheet.write_xlsx(rows, args.out)
    print(f"{len(rows)} legacy-size VMs written to {args.out} (load it with --file or in the web UI)")


def cmd_discover(args, input_fn=input):
    """Read-only tenant scan: Feb-2027 price impact, proposed targets, NICs and disks (with migration effort)."""
    tenant = ensure_login(args, input_fn)
    ctx = Context(workdir=args.workdir, offline=True, tenant_id=tenant, echo=print)
    subs = ctx.subscriptions(echo=None)
    if not subs:
        sys.exit(f"No subscription visible in tenant {tenant}")
    by_key = {k.lower(): s["id"] for s in subs for k in (s["id"], s["name"] or "")}
    if args.subscription:
        missing = [x for x in args.subscription if x.lower() not in by_key]
        if missing:
            sys.exit(f"Unknown subscription(s) in tenant {tenant}: {', '.join(missing)}")
        ids = list(dict.fromkeys(by_key[x.lower()] for x in args.subscription))
    elif args.all_subscriptions or args.non_interactive:
        ids = [s["id"] for s in subs if s["state"] == "Enabled"]
    else:
        for i, s in enumerate(subs, 1):
            print(f"  {i:3}. {s['name']}  {s['id']}  {'' if s['state'] == 'Enabled' else s['state']}")
        pick = ask("Subscriptions to scan (numbers like 1,3-4 or 'all')", "all", input_fn)
        if pick.strip().lower() == "all":
            ids = [s["id"] for s in subs if s["state"] == "Enabled"]
        else:
            idx = set()
            for part in pick.replace(" ", "").split(","):
                a, _, b = part.partition("-")
                if a.isdigit():
                    idx.update(range(int(a), int(b or a) + 1))
            ids = [subs[i - 1]["id"] for i in sorted(idx) if 0 < i <= len(subs)]
    res = ctx.discover(ids, check_skus=args.check_skus, echo=print)
    rows = [r for r in res["rows"] if r["modernize"] or not args.only_impacted]
    s = res["summary"]
    print(f"\n{s['vms']} VM(s) scanned in {len(ids)} subscription(s): {s['impacted']} impacted "
          f"(regional {s['regional']}, legacy v1/v2 {s['legacy']}, both {s['both']}); {s['eol']} with an end of life "
          f"({s['eol_only']} without price impact); {s['modernize']} to modernize")
    for r in rows:
        if not r["modernize"]:
            continue
        tg = ", ".join(c["short"] + ("(n/a)" if c["available"] is False else "") for c in r["targets"][:4]) or "-"
        eol = f" EOL {r['eol']['date']}" if r["eol"] else ""
        print(f"  {r['name']:<28} {r['power']:<12} {r['location']:<15} {sizes.short(r['size'] or ''):<16} "
              f"{'+'.join(r['impact']['codes']) + eol:<42} disks={len(r['disks'])}/{r['disk_effort']:<7} -> {tg}")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix.lower() == ".json":
        out.write_text(json.dumps({**res, "rows": rows}, indent=2, default=str), encoding="utf-8")
    elif out.suffix.lower() in (".xlsx", ".xlsm"):
        spreadsheet.write_xlsx(discover.to_vmrows(rows, only_impacted=True), str(out))
    else:
        with open(out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(discover.CSV_HEADER)
            w.writerows(discover.csv_rows(rows))
    print(f"Written to {out}" + (" (impacted VMs, same format as the Target_Models spreadsheet)"
                                 if out.suffix.lower() in (".xlsx", ".xlsm") else ""))


def main(argv=None, input_fn=input):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--tenant", help="Entra tenant ID (asked if omitted)")
        p.add_argument("--workdir", default="vmmig-runs", help="folder for logs, exports, snapshots list, rollback plans")
        p.add_argument("--i-understand", action="store_true", help="acknowledge the warning (non-interactive runs)")
        p.add_argument("--non-interactive", action="store_true", help="never prompt (use with --i-understand)")

    for name in ("assess", "migrate"):
        p = sp.add_parser(name)
        common(p)
        p.add_argument("--file", help="spreadsheet (.xlsx) or resource-ID list (.csv/.txt)")
        p.add_argument("--vm", nargs="*", help="VM names to process (default: interactive selection)")
        p.add_argument("--all", action="store_true", help="all VMs not already migrated")
        p.add_argument("--target", help="target size for every selected VM (e.g. D4ads_v6)")
        p.add_argument("--target-label", help="pick the candidate with this label, e.g. 'CG AMD', 'MS Reco w/o disk'")
        p.add_argument("--rg", help="override the resource group of every VM")
        p.add_argument("--sub-map", nargs="*", help="NAME=subscriptionId mappings for the spreadsheet names")
        p.add_argument("--offline", action="store_true", help="provisional assessment from the file only (no Azure call)")
        if name == "migrate":
            p.add_argument("--execute", action="store_true", help="really change Azure (default is DRY-RUN)")
            p.add_argument("--snapshot-rg", help="resource group for the snapshots (default: VM resource group)")
            p.add_argument("--snapshot-sku", default="Standard_LRS", choices=["Standard_LRS", "Standard_ZRS", "Premium_LRS"])
            p.add_argument("--restore-point", action="store_true", help="also create a VM restore point")
            p.add_argument("--yes-per-vm", action="store_true", help="do not ask for each VM (DANGEROUS)")
    p = sp.add_parser("rollback")
    common(p)
    p.add_argument("--vm-dir", required=True)
    p.add_argument("--mode", default="auto", choices=["auto", "A", "B"], help="A = resize back, B = recreate from snapshot")
    p.add_argument("--restore-data", action="store_true", help="also restore the data disks from their snapshots")
    p.add_argument("--execute", action="store_true", help="really change Azure (default is DRY-RUN)")
    p = sp.add_parser("inventory")
    common(p)
    p.add_argument("--out", default="legacy_vms.xlsx")
    p = sp.add_parser("discover", help="read-only tenant scan: Feb-2027 price impact, target SKUs, NICs, disks + effort")
    common(p)
    p.add_argument("--subscription", action="append", help="subscription ID or name (repeatable; default: ask)")
    p.add_argument("--all-subscriptions", action="store_true", help="scan every enabled subscription of the tenant")
    p.add_argument("--check-skus", action="store_true", help="check target size availability per region (slower)")
    p.add_argument("--only-impacted", action="store_true", help="write only the VMs to modernize: impacted by the price updates or with an announced end of life")
    p.add_argument("--out", default="vmmig_discovery.csv",
                   help=".csv (one row per VM), .json (full detail) or .xlsx (impacted VMs, loadable by assess/migrate)")

    args = ap.parse_args(argv)
    if args.i_understand:
        warning.banner()
        print(f"{warning.BOLD_RED}Warning acknowledged with --i-understand.{R}")
    elif not warning.confirm_understanding(input_fn):
        return 2
    if args.cmd in ("assess", "migrate"):
        args.yes_per_vm = getattr(args, "yes_per_vm", False)
        cmd_assess(args, migrate=args.cmd == "migrate", input_fn=input_fn)
    elif args.cmd == "rollback":
        cmd_rollback(args, input_fn)
    elif args.cmd == "discover":
        cmd_discover(args, input_fn)
    else:
        cmd_inventory(args, input_fn)
    return 0


if __name__ == "__main__":
    if os.name == "nt":
        os.system("")
    sys.exit(main())
