# Batch migration toolkit: legacy v1/v2 VM sizes → v6/v7 (v5 fallback)

> [!CAUTION]
> **⚠️ WARNING – NOT VALIDATED FOR PRODUCTION ⚠️**
> **These scripts and the web interface were written to HELP the migration team. They are provided AS-IS, with no warranty. They are not a Microsoft product and are not covered by any support agreement. They HAVE NOT BEEN VALIDATED FOR PRODUCTION. You MUST review, test on non-production VMs and validate them under your own change process before running them in production.**

$\color{red}{\textbf{WARNING: NOT VALIDATED FOR PRODUCTION. Review, test and validate before any production use.}}$

The CLI and the web UI print the same warning. They also ask you to type a confirmation sentence before they do anything.

**Contents:** [What has been done](#what-has-been-done) · [What it does](#what-it-does) · [How to deploy](#how-to-deploy) · [How to use: web interface](#how-to-use-web-interface) · [How to use: command line](#how-to-use-command-line) · [Test status](#test-status) · [Known limitations](#known-limitations)

---

## What has been done

The toolkit was written to support the STMicroelectronics / Capgemini migration of about 155 VMs off the retiring v1/v2 sizes (Av2, Bv1, Dv2/DSv2, Fsv2…). It turns the per-VM manual procedure (scripts `00`–`12W` at the repository root) into one assessed, repeatable and reversible batch process.

| Date | Version | What changed |
|---|---|---|
| 2026-11-30 | `d9c74cc` | First version: Python CLI + local web UI. Spreadsheet loader (*Target Models by Microsoft & Capgemini* format, or a CSV of resource IDs), control-plane and in-guest assessment, decision rules with a doable alternative, snapshots, per-VM rollback plan, dry-run by default, 27 unit tests |
| 2026-12-02 | `da87e3b` | Fixes from the live end-to-end validation on 20 Gen1 Windows lab VMs: `modernize-rebuild` path (Azure refuses the in-place resize between sizes with and without a SCSI resource disk), staging size for A_v2/D_v2 (no Trusted Launch), Intel v6 twin when AMD v6 is not offered in the region, v5 fallback for WS2016, rollback B with `restore_data`, previous runs re-attached after a restart |
| 2026-12-03 | `bb7e313` | Always-visible mode banner in the web UI (purple = offline preview, orange = live dry-run, red = live) |
| 2026-12-03 | `61a7ce2` | `az` calls retried on transient network errors (DNS, reset, timeout); a change is retried only if it never reached Azure. Clearer message when a run failed before any change |
| 2026-12-04 | `abfd46a` | Already migrated VMs reported `OUT_OF_SCOPE` (spreadsheet still lists the old size) and the live size shown; Bsv2 recognised as current generation; the old *System Reserved* partition no longer takes the letter D: after MBR2GPT; failed runs that changed nothing are no longer shown after a restart |
| 2026-12-04 | `c1ca080` | Offline preview: when the OS cannot be guessed from the VM name, no misleading "Linux" message and no plain-resize GO |
| 2026-12-03 | `49ded79` | Read-only **tenant discovery**: subscriptions → every VM, Feb-2027 price impact (regional increase / v1-v2 legacy), proposed v6/v7 targets (v5 fallback), NICs, managed disks and their migration effort |
| 2026-12-07 | `ddaa967` | **PDF assessment report** with charts (web export link, CLI, standalone script) |
| 2026-12-07 | `90d9b3b` | Feb-2027 price impact in every assessment (current size and chosen target) |
| 2026-12-08 | `5e12676` | Announced **end-of-life** dates of the VM size series (assessment, discovery, CSV, PDF), link to the Microsoft Learn retirement list |
| 2026-12-08 | `0ec3f7f`, `86f66ef` | Discovery results listed in the VMs table (per-row NIC / disk / target details), Region and Price impact / end-of-life columns |
| 2026-12-08 | `5b7053d`, `e8bc323`, `312f680` | Dark tabbed dashboard, GitHub commit hash and date in the header, jobs / log console docked at the bottom of every tab |
| 2026-12-08 | `6db1200` | Targets also proposed for VMs with a known end of life (*VMs to modernize*); VM power state (Running / Deallocated / Stopped…) in the table, summary, CSV, CLI and PDF; tab renamed *Discover spreadsheet* |
| 2026-12-08 | `8bf6c33` | VM table filters (impact, region, power state, assessment); the PDF shows the disk effort only for assessed VMs |
| 2026-12-08 | see git log | **DONE** status after a completed migration; aligned column widths; PAYG price (region + OS) of the current size and of the proposed targets, and the price after the Feb-2027 increase vs today's cost; compact *Current* column with a VM details popup; **Peaks** read from Azure Monitor (30 days) during the assessment, or the reason why not |
| 2026-12-09 | see git log | Console: append-only live log with download, exceptions / error messages of every call logged; commands in blue, warnings in orange, errors in red |

## What it does

For each VM listed in a spreadsheet (the *Target Models by Microsoft & Capgemini* format, or a plain list of resource IDs), the tool works in four stages.

1. **Assess.** It collects the full current state of the VM. Nothing is changed.
   - Control plane: size, generation and security type, OS and image, disks (managed or unmanaged, ephemeral, Premium, shared, Ultra, Write Accelerator), NICs and Accelerated Networking, zone, availability set, PPG, dedicated host, capacity reservation, Spot, locks, extensions (ADE, ASR), Azure Backup policy type, target SKU availability and restrictions in the region and zone, and vCPU quota.
   - Guest, through Run Command, read-only and only when the VM is running:
     - Windows: version and build, MBR or GPT, partition count, `MBR2GPT /validate`, BitLocker, `stornvme` start type, pagefile and temp disk `D:` content, free space on C:, pending reboot.
     - Linux: distribution and version, partition table, EFI system partition and fstab, `/dev/sdX` entries in fstab, initramfs tool, nvme and pci_hyperv modules in the newest initramfs, unsigned or DKMS modules, resource disk content.
2. **Decide** (`vmmig/rules.py`, pure and unit-tested). This gives a verdict, the reasons, a step plan and a *doable alternative* when the chosen target will not work.
3. **Back up and migrate.** This only runs after the assessment is GO and you confirm. The default is **DRY-RUN**.
4. **Roll back.** A rollback plan is written for every VM before any change, and there is a `rollback` command.

### Verdicts

| Verdict | Meaning |
|---|---|
| `GO` | The target is feasible. The migration can be launched. |
| `ACTION_REQUIRED` | Feasible after a manual fix, for example: Backup policy Standard→Enhanced, disable ASR, remove a ReadOnly lock, fstab using `/dev/sdX`, quota. |
| `INCOMPLETE` | Guest checks are mandatory for this path but could not run (VM deallocated or Run Command failed). Start the VM and assess again. |
| `NOT_FEASIBLE` | The chosen target cannot work. The reason is shown with a **suggested alternative** (usually the v5 equivalent). |
| `OUT_OF_SCOPE` | The VM is already on a current size, or the data is not usable. |

Every assessment also reports the **Feb-2027 price impact** (`price_impact` in the JSON, `PRICE_2027` info line, extra CSV columns): the current size is checked against the regional increase (same rules and source as the tenant discovery below) and the legacy v1/v2 price update, and the chosen target is checked against the regional increase too. The price impact is informational: it never changes the verdict.

When Microsoft has announced a **retirement (end-of-life) date** for the current or target size series, the assessment shows it too (`end_of_life` in the JSON, `EOL` info line, `EOL yyyy-mm-dd` badge in the UI, CSV columns, PDF). Dates come from a built-in table taken from [Microsoft Learn - VM size retirements and capacity restrictions](https://learn.microsoft.com/azure/virtual-machines/sizes/lifecycle/retirements-and-capacity-restrictions); when a size is not listed there, no date is shown. The page links to that Learn article.

### Migration paths

| Path | When | Steps |
|---|---|---|
| `resize` | The target supports the current generation and disk controller (e.g. v5 fallback, Bsv2) | snapshot → deallocate → resize → start → post-check |
| `rebuild` | Windows when moving between sizes *with* and *without* a SCSI resource (temp) disk (an in-place resize is refused) | snapshot → delete the VM object (disks and NICs kept, deleteOption=Detach) → recreate it on the target size from the same disks |
| `modernize-inplace` | The target is v6/v7 (Gen2 + Trusted Launch + NVMe only) and the resource-disk class does not change (Linux, or a Windows VM already on a size without a resource disk) | snapshot → guest prep (Windows: pagefile off D:, hibernation off, MBR2GPT, `stornvme` start=0. Linux: add nvme and pci_hyperv to the initramfs and verify) → deallocate → Gen1 → Trusted Launch upgrade → controller set to NVMe + resize → start → post-check |
| `modernize-rebuild` | As above, plus a resource-disk crossing on Windows. **This is the normal path for every Windows v1/v2 VM going to v6/v7**, including the "d" sizes: their NVMe temp disk is *not* a resource disk for Azure (`MaxResourceVolumeMB=0`), so Azure refuses the in-place resize with `OperationNotAllowed: changing from resource disk to non-resource disk VM size` (verified live) | as above, with a rebuild instead of a resize |

When v6/v7 is **not possible**, the tool says why and proposes the v5 equivalent, which still supports SCSI and Gen1. Typical reasons:
- Windows Server 2012 R2 or 2016 (no MBR2GPT Gen1 upgrade, or no NVMe support);
- Linux older than the NVMe minimum, CentOS, Debian or Azure Linux Gen1 upgrade;
- Azure Disk Encryption on Linux;
- MBR with 4 partitions, no EFI partition, no `stornvme` driver or no initramfs tool;
- target SKU not available in the zone or region.

The Microsoft recommendation is to migrate these VMs to v5 now, then modernise the OS so they can move to v6/v7 later.

## Backup and rollback

Before any change the tool writes the following, per VM, to `vmmig-runs/<subscription>/<rg>/<vm>/`:
- `vm.json` (full VM export), `extensions.json`, `assessment.json`, `facts.json`;
- `snapshots.json`: incremental snapshots of the OS disk **and every data disk**, with the target `--snapshot-sku` and `--snapshot-rg`, plus an optional `--restore-point`;
- `ROLLBACK.md` and `rollback.sh`: a human-readable plan and the exact commands;
- `migration.log`: every `az` command and its result.

Disk and NIC `deleteOption` values are set to `Detach` during the migration, so a rebuild never deletes data. The original values are restored afterwards.

| Rollback mode | Used when | What it does |
|---|---|---|
| **A** | No Gen2/Trusted Launch change was made (resize or rebuild) | Deallocates the VM, resizes it (or recreates it) back to the original size, and starts it |
| **B** | The VM was upgraded to Gen2/Trusted Launch (this upgrade is irreversible in place) | Creates a new OS disk from the pre-migration snapshot (Gen1), recreates the VM with `--security-type Standard` on the original size and controller, and reattaches the data disks (optionally restored from snapshots with `--restore-data`) |

`--mode auto` picks A or B from the migration log.

**Network errors.** A read is retried up to 5 times over about 6 minutes when the network fails: DNS, connection reset or timeout. A change is retried only when it failed before reaching Azure (DNS failure, connection refused or timed out), so it is never sent twice. If the network is still down after the retries, the run stops and `state.json` shows the steps already done. If no step was done, nothing was changed and you can run the migration again; the web interface does not show such a run again after a restart.

**Already migrated VMs.** If a VM already runs a current size (v5 or later, or Bsv2) while the spreadsheet still lists its old retiring size, the assessment returns `OUT_OF_SCOPE` (already migrated). The *Current* column then shows the live size ("Azure now: …"). To move a v5 VM again, for example to v6 after an OS upgrade, load it from a resource-ID CSV.

**Old System Reserved partition after MBR2GPT.** MBR2GPT keeps the 500 MB *System Reserved* partition as a GPT data partition, and Windows gives it the letter D: at the next boot. That takes D: away from the temp disk or a data disk. Guest preparation B now sets *NoDefaultDriveLetter* on that partition right after the conversion. The assessment reports a VM that is already affected as `D_SYSTEM_RESERVED`, and you can fix it with `Remove-PartitionAccessPath`.

## How to deploy

The toolkit is not a service: it runs **on the operator's workstation** (Windows, Linux or WSL) or on an admin jump host with network access to `management.azure.com`. Nothing is installed in Azure or inside the VMs: the guest checks are short scripts sent through *Run Command* and removed by Azure afterwards.

### Prerequisites

- Python 3.10+ and Git.
- Azure CLI 2.60+ (`az login` is started by the tool if needed).
- Permissions: *Virtual Machine Contributor* and *Disk Snapshot Contributor* (or Contributor) on the VM resource groups, *Reader* on the subscriptions and on the Recovery Services vaults (Reader also covers the Azure Monitor metrics used for the Peaks column), plus `Microsoft.Compute/virtualMachines/runCommand/action` for the guest checks.
- The VMs must be **running** for the assessment (guest checks) and for the migration.

### Installation

```powershell
git clone https://github.com/JRmon42/VMReplacement.git
cd VMReplacement/batch-migration
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # Linux/WSL: source .venv/bin/activate
pip install -r requirements.txt      # openpyxl, flask
python -m unittest discover -s tests # 32 offline tests, no Azure call
az login --tenant <tenant-id>
```

To update an existing clone: `git pull`, then restart the web interface.

### Components

| File | Role |
|---|---|
| `webapp.py` + `templates/index.html` | Local web interface (Flask, bound to 127.0.0.1, per-session token) |
| `vmmig_cli.py` | Command-line interface (assess / migrate / rollback / inventory) |
| `vmmig/spreadsheet.py` | Reads the Capgemini spreadsheet or a CSV of resource IDs, writes the report |
| `vmmig/collect.py` | Collects the VM facts (control plane + Run Command guest checks) |
| `vmmig/rules.py` | Decision rules: verdict, reasons, path, step plan, doable alternative (pure, unit-tested) |
| `vmmig/sizes.py` | Size catalogue and transforms (v6/v7 twin, v5 fallback, staging size) |
| `vmmig/migrate.py` | Executes the plan, snapshots, rollback A/B |
| `vmmig/azcli.py` | Wrapper around `az` (logging, dry-run, network retries) |
| `vmmig/guest/*.ps1, *.sh` | In-guest checks and preparation (Windows / Linux) |
| `vmmig-runs/` (created at run time) | Per-VM work folder: exports, snapshots list, logs, rollback plan |

### Inputs the tool asks for

The tool **asks** for anything it needs:
- the tenant ID;
- the subscription IDs for the subscription *names* used in the spreadsheet (or `--sub-map NAME=id`);
- a resource group override;
- the VMs to process;
- the target per VM (among the candidates proposed in the spreadsheet: `CG AMD`, `CG Intel`, `MS AMD +disk`, `MS AMD w/o disk`, `MS Intel w/o disk`, `MS L2L +disk`, `MS Reco w/o disk`, or any other size);
- the snapshot options;
- a confirmation for each VM.

## How to use: recommended workflow per wave

1. Generate or update the spreadsheet (`inventory` command, or the Capgemini sheet).
2. Start the VMs of the wave, open the web interface, switch to **Live** (dry-run on).
3. Select the VMs and the target column, **Assess**, review every verdict, apply the suggested alternatives or fix the `ACTION_REQUIRED` items, assess again.
4. Run a **dry-run** migration and review the commands in `migration.log`.
5. In the change window: switch dry-run off, **Migrate** the GO VMs (mind the regional vCPU quota when sizes go up), let the application owners validate.
6. If an application does not work: **Rollback** (A or B) from the same row.
7. Keep the work folder `vmmig-runs/` (logs, exports, rollback plans) until the wave is closed, then delete the snapshots.

## How to use: command line

```powershell
cd batch-migration
pip install -r requirements.txt

# 1. assess (read-only): pick VMs and target interactively
python vmmig_cli.py assess --file Target_Models.xlsx
python vmmig_cli.py assess --file Target_Models.xlsx --vm azubl00003 --target-label "CG AMD"
python vmmig_cli.py assess --file Target_Models.xlsx --all --offline     # no Azure call, provisional

# 2. migrate: DRY-RUN by default (prints every command, changes nothing)
python vmmig_cli.py migrate --file Target_Models.xlsx --vm azubl00003 --target D4ads_v6
python vmmig_cli.py migrate --file Target_Models.xlsx --vm azubl00003 --target D4ads_v6 --execute

# 3. rollback (DRY-RUN by default)
python vmmig_cli.py rollback --vm-dir vmmig-runs/<sub>/<rg>/azubl00003 --execute

# inventory: Resource Graph -> spreadsheet in the same format
python vmmig_cli.py inventory --out legacy_vms.xlsx

# discover (read-only): every VM of the tenant -> Feb-2027 price impact, target SKUs, NICs, disks + effort
python vmmig_cli.py discover --all-subscriptions --out discovery.csv          # one row per VM
python vmmig_cli.py discover --subscription Prod --subscription <sub-id> --check-skus --out discovery.json
python vmmig_cli.py discover --all-subscriptions --only-impacted --out impacted.xlsx   # loadable by assess/migrate --file
```

`--file` also accepts a `.csv`/`.txt` with one resource ID per line (optional second column: target size).

`assess` writes `assessment_report.csv`, `assessment_report.json` and **`assessment_report.pdf`** in the work folder.

## PDF assessment report

`vmmig/pdf_report.py` fills a landscape A4 PDF (reportlab, no system library needed) from the assessment results:

- Feb-2027 price impact of every assessed VM (regional increase and/or v1/v2 legacy update) and whether the chosen target is itself subject to the regional increase;
- cover page with KPI cards (VMs, Go, Action required, Not feasible, Incomplete), scope and the "not validated for production" warning;
- charts: verdict pie, migration paths, current vs target capacity (vCPU / memory), series moves, price impact, top findings;
- VM overview table with coloured verdicts, key findings and suggested alternative (plus the migration status when a run exists);
- one detail card per VM: current / target spec, OS, generation, security type, controller, blockers / actions / missing / warnings / info, migration plan;
- when a tenant discovery was run: price-impact and disk-effort pies, VMs to modernize (price impact or end of life) by region and series, and a table of those VMs with power state, end-of-life date, proposed targets, disks and effort. The disk effort is only reported for VMs that **have been assessed** ("not assessed" otherwise; with no assessed VM the effort pie becomes a power-state pie);
- the power state of each VM (overview and detail card).

Web: after assessing, use **Export the assessment report (PDF, with charts)** under the VM table (`GET /api/report.pdf`).
Standalone, from saved results:

```powershell
python -m vmmig.pdf_report --out report.pdf vmmig-runs/assessment_report.json
python -m vmmig.pdf_report --out report.pdf vmmig-runs/                       # every */assessment.json below
python -m vmmig.pdf_report --out report.pdf --discovery discovery.json vmmig-runs/
```

## Tenant discovery (price-impact scan)

`discover` (CLI) and the **Discover tenant** tab (web UI) scan the tenant automatically instead of starting from a
spreadsheet. The scan is **read-only**. It uses Azure Resource Graph through `az rest`, and the optional availability check uses `az vm list-skus`.
It only needs `az login` (Reader on the subscriptions) and works in offline and live mode.

1. List the subscriptions of the tenant (the tenant from Settings, or every tenant of the current `az login`) and pick some or all of them.
2. List every VM of the selected subscriptions with: size, series, OS, power state, Hyper-V generation, disk controller, security type, zone or availability set.
3. Flag the VMs impacted by the price updates announced in the Azure Service Health advisory
   ([Microsoft Q&A](https://learn.microsoft.com/answers/questions/6025662)):
   - **Regional increase from 2027-02-01**: westeurope +9 %, northeurope +17 %, francecentral / francesouth +11 %,
     norwayeast / norwaywest +9 %, southeastasia +8 %. It applies to **every series except** Bv1, D, Ds, F, Fs, G, Gs, L, NP, HCS,
     Av2, Amv2, Dv2, Dsv2, Fsv2, Lsv2, Dsv7, Ddsv7, Dlsv7, Dldsv7, Esv7 and Edsv7.
   - **Legacy v1/v2 price update**: the excluded v1/v2 series above, in every region. The advisory gives no percentage.
4. Propose target sizes for each **VM to modernize**, best first. A VM is to modernize when it is impacted by the price updates **or** when its size has an announced **end of life** (e.g. Dsv3 / Esv3 on 2029-11-15, even in a region without price increase):
   - **v7 Intel**, which is excluded from the regional increase;
   - then v6 AMD, v6 Intel, Falsv6 for compute-type sizes;
   - then a v7 without temp disk (Linux only);
   - then the **v5 fallback** (Gen1/SCSI, no OS change).
   
   B v1 goes to Bsv2/Basv2, and L v1/v2 to Lsv3/Lasv3. Sizing keeps at least the same vCPU **and** memory: D13_v2 → E8, and G2 → E8 (not E4). With `--check-skus` (or the checkbox), each target is marked available or restricted in the VM's region and subscription.
   Specialised series (GPU NC / NV, HPC HB / HC, confidential DC, M, NP) get **no automatic proposal**: the VM is flagged "no automatic proposal" with a link to the Microsoft retirement guide, to pick the successor by hand (it often needs a new disk or a different security type, not a resize).
5. List each VM's **NICs**: private and public IPs, subnet, NSG, Accelerated Networking.
6. List each VM's **managed disks** with their type, size, performance, caching, generation, controllers, sharing and encryption, plus a **migration effort** and the reasons for it:

| Effort | Typical reason (rated for a v6/v7 Gen2 + NVMe target; v5 / Bsv2 fallbacks keep the disks unchanged) |
|---|---|
| None | OS disk already Gen2 and NVMe-capable, nothing to change on the disk (guest drivers still checked by Assess) |
| Low | data disk re-presented as an NVMe namespace (fstab by UUID / drive letters); OS disk not yet tagged NVMe-capable; Premium SSD v2 |
| Medium | Gen1 OS disk → Gen2 / Trusted Launch (+ MBR2GPT on Windows); Ultra Disk; Windows ADE |
| High | shared disk (`maxShares` > 1); Linux ADE (not supported with NVMe); unmanaged VHD; ephemeral OS disk |
| Blocker | Write Accelerator (M-series only) |

The Discover tenant tab shows the counts: VMs to modernize, price impacted, end of life announced (and how many without price impact), power states, and per-region, per-series and per-effort counts; it has no VM table of its own. When the scan finishes, the VMs are listed directly in the **VMs** tab (the page switches to it automatically) (only the VMs to modernize, or all of them if **only VMs to modernize (price impact or end of life)** is unchecked), with the proposed targets as candidates for the usual assess → migrate flow. Each row shows a **power state** badge (Running, Deallocated, Stopped = still allocated and billed, Starting / Stopping / Deallocating, or "state unknown" for spreadsheet VMs until they are assessed in live mode; the assessment refreshes it), the series, OS / generation / controller, and NIC / disk counts with the maximum disk effort. **Click the Current cell** to open a popup with all the VM details (subscription, RG, region, size, zone / availability set, load, resource ID, price impact / end of life, assessment items and plan, migration run, NICs, disks and proposed targets; Esc or a click outside closes it). Click ▸ on the VM name (or **Expand all**) for the NIC, disk and target details. **Reload scan results into the VM table** brings them back after loading a spreadsheet. **Download discovery (CSV)** exports one row per VM.

**Filters** (chips under the VMs toolbar, with counts) show or hide VMs by **impact** (€ regional increase, € legacy v1/v2, end of life known, not impacted), **region**, **power state** and **assessment** status. Click a chip to hide / show that category, double-click to show only it, **show all** to reset. A VM is shown when, in every group, at least one of its values is visible. For example, a legacy VM with an end of life stays visible while either chip is on. The choice is kept in the browser; **Select all** only selects the visible VMs.

**PAYG prices**: the VMs table shows the pay-as-you-go list price of the current size (*Current* column) and of every proposed target (target drop-down, the line under it for the selected target, the ▸ details and the VM popup), **in the VM region** and for its OS (Windows or Linux rate; `*` = OS unknown, Linux rate), per month (730 h, hourly price in the tooltip) with the difference against the current size in %. Each price is followed by **"- after price increase: <price>/mo (+x%)"**: the price from 2027-02-01 with the regional increase of the VM region (e.g. +9% in westeurope; *no increase for this size* for series that are excluded or outside the 7 regions), compared with **the VM's actual cost today** (current size, today's price). For legacy v1/v2 sizes it says *% not published* (the advisory gives no percentage). Prices come from the public [Azure Retail Prices API](https://learn.microsoft.com/rest/api/cost-management/retail-prices/azure-retail-prices) (no sign-in, also in offline preview; needs internet access), are cached 24 h by the web server, and are list prices: no discount, reservation, savings plan or Azure Hybrid Benefit, and today's price (the after-increase projection is computed from the advisory percentages). The currency (EUR by default) is selected above the filters.

**Status** shows the assessment verdict, then **DONE** (green, "migrated to <size>") once the migration of the VM completed; the Assessment filter has a matching *done* chip.

**Peaks** (CPU / memory load): the live assessment reads the last **30 days** of Azure Monitor platform metrics (`Percentage CPU`, `Available Memory Bytes`, hourly grain). The column shows the **highest hourly average** (sustained load, the value to use for sizing); the tooltip adds the 1-minute maximum and the average. It shows **N/A** until the VM is assessed. After the assessment, when there is no Azure Monitor value, the spreadsheet value is shown (labelled *spreadsheet*), otherwise the **reason**: offline preview, no permission (needs **Monitoring Reader** or Reader on the VM), no data in 30 days (VM deallocated all along), memory metric not emitted for this VM / OS, or the Azure Monitor error.

## How to use: web interface

```powershell
python webapp.py --port 5000 --workdir vmmig-runs
# open http://127.0.0.1:5000  (bound to localhost only, per-session token)
```

The page is a dark dashboard with tabs: **Settings**, **Discover tenant**, **Discover spreadsheet** and **VMs** (with a VM count). A **console** docked at the bottom of the page shows, from every tab, a live log that grows at the bottom like a log file (it scrolls automatically unless you scrolled up), with a running / done / error summary of the jobs. Executed `az` command lines are shown in **blue** (`[CHANGE]` commands in bold), their output in grey, warnings (e.g. a failed call handled by the tool, an API request rejected with HTTP 4xx) in **orange**, and errors (failed jobs and calls, exceptions with their full Python traceback, browser-side network / JavaScript errors) in **red**. **Download log** saves the whole log (up to 20,000 lines, plus the version, mode and tenant, and the browser-side errors) as a `vmmig-console-<date>.log` text file for analysis. Drag its top edge to resize it, or click **Hide / Show** to collapse it to its title bar; the size and state are remembered. The header shows the current mode, DRY-RUN, the tenant and the loaded file, plus a **Reload** button. Under the title, the header shows the **GitHub commit** (short hash, linked to the commit on GitHub) and its **commit date**, so you can check which version is running. In a git clone it comes from `git log` (`+ local changes` when files were modified). In a GitHub **Download ZIP** it comes from `vmmig/_version.txt`, which GitHub fills in when it builds the ZIP (the `export-subst` setting in `.gitattributes`). Otherwise it shows `commit unknown`. Restart the web server after updating the code. The active tab is remembered, and each tab has its own URL (`#settings`, `#discover`, `#sheet`, `#vms`; `#log` opens the console). After an upload or a discovery scan the page switches to the VMs tab.

1. Acknowledge the red warning by typing the confirmation sentence.
2. **Settings**: offline preview, or live mode (tenant and subscription mapping). Live mode starts in **dry-run**. The app always starts in **offline preview**, so apply the settings again after each restart. A coloured banner under the title shows the current mode: purple = offline preview, orange = live dry-run, red = live with changes applied. In offline preview every result is provisional: the spreadsheet has no OS column, so the OS type is guessed from the VM name (ST convention `azu?w…` / `azu?l…`). If it can't be guessed, the result stays `INCOMPLETE` until you run a live assessment.
3. **Discover** the tenant (Discover tenant tab, see above; the VMs land in the VMs tab), **or upload** the spreadsheet (or any spreadsheet in the same format, or a CSV of resource IDs).
4. The table lists every VM. You can select VMs one by one or **all in one click**. It has a **Region** column and a **Price impact (Feb 2027) / end of life** column for every VM (scanned or from the spreadsheet; without a region in the spreadsheet the regional increase shows as not evaluated until the VM is assessed).
5. **Choose the target size** among the candidates from the spreadsheet. The *Assess* button stays greyed out until a target is selected.
6. **Assess**: the verdict is shown for each VM, and the price column is refreshed with the assessment's **Feb-2027 price impact** badge (`€ +9% region`, `€ legacy v1/v2` or `€ not impacted`, plus `target +x%` when the chosen target is itself in the regional increase; hover for details). If the target will not work, the reason and a **doable alternative** are shown, and one click applies the alternative.
7. **Migrate** is only enabled after an assessment confirmed feasibility (GO). It requires typing a confirmation, and is dry-run unless live execution is explicitly enabled.
8. Download `report.csv`, or **export the PDF report** (link under the VM table once a VM is assessed). Rollback is available per migrated VM.

## Test status

Live end-to-end validation was run on 2 December 2026 through the **web interface**, in a Microsoft lab subscription (resource group `LifeCycleWorkbook-rg`, region denmarkeast). It used 20 **Gen1 Windows** VMs, one per legacy size of the Capgemini sheet (A2_v2 … F32s_v2; WS2016, WS2019 and WS2022), and a spreadsheet in the Capgemini format (`Lab_Target_Models_LifeCycleWorkbook-rg_20VMs.xlsx`).

| Test | Result |
|---|---|
| 49 offline unit tests (`python -m unittest discover -s tests`), including discovery (price-impact rules, target sizing, disk effort, Resource Graph join, web endpoints) and the PDF report (generator + `/api/report.pdf`) | ✅ pass |
| Live **read-only** tenant discovery (3 subscriptions, CLI and web API, with and without the SKU availability check, xlsx / csv / json output) | ✅ |
| Web guards: red warning, token (403), acknowledgement (409), wrong phrase, wrong tenant / login tenant (400), file-type check, Assess disabled without a target, Migrate refused when not GO / target changed / wrong confirmation / previous run failed | ✅ |
| Live assessment of the 20 VMs (Azure side + Run Command in the guest), about 8 min with 4 workers | ✅ 9 GO, 11 NOT_FEASIBLE with reason and alternative (AMD v6 sizes not offered in denmarkeast → Intel v6 twin; WS2016 → v5) |
| Live DRY-RUN migration | ✅ commands logged, nothing changed |
| **Real migration** `resize` (F4s_v2 → D2ds_v5, Gen1 kept) | ✅ |
| **Real migration** `rebuild` (B2ms → B2s_v2) | ✅ |
| **Real migration** `modernize-rebuild` with staging size (A2_v2 → D2ls_v6): MBR2GPT, Gen1 → Trusted Launch, NVMe, rebuild | ✅ GPT, Secure Boot on, NVMe, boots |
| **Real migration** `modernize-rebuild` WS2022 DS2_v2 → D2ads_v6, F2s_v2 → D2ls_v6, and B4ms → D4ads_v6 **with a data disk** | ✅ data disk kept, pagefile moved to C:, raw NVMe temp disk |
| **Real migration** WS2016 B1ms → D2lds_v5 (v5 alternative, Gen1 kept) | ✅ |
| `modernize-inplace` on Windows SCSI-temp sizes | ❌ refused by Azure (`OperationNotAllowed: changing from resource disk to non-resource disk VM size`). Found during the test; the rules now choose `modernize-rebuild` (see Migration paths) |
| Failed run left in a partial Gen2 state → refused re-migration → **rollback B** → re-assessment → successful migration | ✅ |
| **Rollback A** (D2ds_v5 → F4s_v2) | ✅ |
| **Rollback B** from Gen2/TL/NVMe v6 back to the original Gen1 size (A2_v2, F2s_v2, DS2_v2), and **rollback B with `restore_data`** (B4ms) | ✅ Gen1 (V1) MBR disk, Standard security, boots, data disk attached, deleteOption restored |
| Web server restart: previous runs re-attached from the work folder, rollback still available | ✅ |
| Network loss during a run (DNS failure on `management.azure.com`) → run stopped before any change, VM untouched; retries added (unit-tested) | ✅ |
| Second full live assessment of the 20 VMs by the Microsoft CSA (3–4 Dec): verdicts checked against `az vm list-skus` and quotas; anomalies found and fixed (`abfd46a`), affected VMs re-assessed live (already migrated → `OUT_OF_SCOPE`, temp disk D: still detected on unmigrated VMs) | ✅ |
| Old *System Reserved* partition holding D: after MBR2GPT: letter removed live on the 2 affected VMs (same code as the new guest preparation step) | ✅ |
| `report.csv` | ✅ |
| PDF report generated from the live assessment results (`python -m vmmig.pdf_report vmmig-runs/`) | ✅ |
| `linux_assess.sh` / `linux_post.sh` executed on Ubuntu (WSL), `bash -n` on all shell scripts, PowerShell parser on all `.ps1` | ✅ |

Why the lab covers only Gen1 Windows: the Capgemini scope is mostly Windows Server on Gen1 v1/v2 sizes, which is the hardest path (MBR2GPT, Trusted Launch, NVMe, resource-disk rebuild). Linux, zones, availability sets, Backup, ADE and locks depend on the customer environment (images, policies, vaults, encryption keys) and must be tested on real ST non-production VMs; the rules for them are covered by unit tests only.

Not validated live: **Linux** migrations (`linux_prep.sh`, in-place NVMe resize), Windows Server 2012 R2, VMs in availability sets / zones / with Azure Backup, Azure Disk Encryption or locks, and the CLI `--execute` path (it shares the same code as the web interface).

**Before production:** run the full cycle (assess → migrate → validate the application → rollback → migrate again) on a few non-production ST VMs of each OS family (WS2019, WS2022, RHEL, Ubuntu, SLES) and in the ST target region (SKU availability differs per region).

## Known limitations

- The prices and catalogue in `vmmig/sizes.py` are a built-in fallback. The live region SKU list takes precedence when available.
- The guest checks need the VM to be running. Deallocated VMs return `INCOMPLETE` for paths that need them.
- Run Command is serialised per VM and can take 1–3 minutes.
- Log lines of concurrent web jobs may be interleaved in the console. Each VM's `migration.log` is accurate.
- Discovery: the legacy v1/v2 price update has no published percentage. Specialised series (N*, H*, M*) are flagged but get no automatic target. VMSS instances are listed but not sent to the migration table.
- The Linux NVMe check falls back to `uname -r` when no initramfs is found.
- SKU availability is per region and subscription: in the lab region (denmarkeast) most AMD v6 sizes (`Dalsv6`, `Dasv6`, `Falsv6`, `Easv6`) were not offered. The tool then proposes the Intel v6 twin (F v6 → D/E v6 with the same vCPU and memory).
- On v6/v7 the NVMe temp disk is presented **raw**. The tool moves the Windows pagefile to C:. Format the temp disk again after each deallocation if an application needs it.
- Rollback B keeps the migrated OS disk (and, with `restore_data`, the current data disks) detached. Delete them yourself once the rollback is validated. Snapshots are never deleted by the tool.
- Run only one web server per port: the web interface refuses to start if the port is already in use (on Windows two servers could otherwise share the port silently).

## Related tools

- [krishna-sunkavalli/vm-retirement-workbook](https://github.com/krishna-sunkavalli/vm-retirement-workbook): Azure Monitor workbook for retirement inventory and readiness scoring
- [JoGbd/az-scout-plugin-vm-sku-modernization](https://github.com/JoGbd/az-scout-plugin-vm-sku-modernization): legacy SKU inventory and v6/v7 scope dashboard
- [gibet-code/az-pricing-updates](https://github.com/gibet-code/az-pricing-updates/blob/main/pricing_updates/ssd_cap_change/README.md): per-disk financial impact of the SSD cap change
- Microsoft Learn: *Upgrade existing Azure Gen1 VMs to Trusted launch*, *SCSI to NVMe migration*
