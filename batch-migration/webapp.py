#!/usr/bin/env python3
"""vmmig web UI (local only). Run:  python webapp.py  then open http://127.0.0.1:5000

!!! WARNING - NOT VALIDATED FOR PRODUCTION !!! Provided AS-IS to help; review, test and validate before production use.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import secrets
import subprocess
import sys
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from flask import Flask, Response, abort, jsonify, render_template, request  # noqa: E402
from werkzeug.exceptions import HTTPException  # noqa: E402

from vmmig import discover, pricing, rules, sizes, spreadsheet, version, warning  # noqa: E402
from vmmig.azcli import Az  # noqa: E402
from vmmig.service import Context  # noqa: E402

MAX_UPLOAD = 20 * 1024 * 1024
LOG_MAX = 20000  # events kept in memory for the console / download
_CMD_RE = re.compile(r"^\s*\[(read|CHANGE|DRY-RUN)\]")
_ERR_RE = re.compile(r"^\s*(->\s*)?(ERROR|Traceback|FAILED)\b")
_WARN_RE = re.compile(r"^\s*(->\s*)?(WARNING|WARN\b|network error|failed rc=)|\(handled by the caller\)", re.I)


def classify(line: str) -> tuple[str, str]:
    """(level, kind) of a job output line: kind 'cmd' = an executed az command line."""
    if _CMD_RE.match(line):
        return "INFO", "cmd"
    if _ERR_RE.match(line):
        return "ERROR", ""
    if _WARN_RE.search(line):
        return "WARN", ""
    return "INFO", ""


class State:
    def __init__(self):
        self.lock = threading.RLock()
        self.acknowledged = False
        self.rows = {}        # key -> VmRow dict
        self.order = []
        self.filename = None
        self.assess = {}      # key -> assessment dict
        self.runs = {}        # key -> migration / rollback state
        self.jobs = {}        # job id -> job dict
        self.busy = set()     # keys with a running job
        self.settings = {"mode": "offline", "tenant": "", "dry_run": True, "workdir": "vmmig-runs",
                         "snapshot_rg": "", "snapshot_sku": "Standard_LRS", "restore_point": False, "sub_map": ""}
        self.ctx = None
        self.prices = pricing.Prices()
        self.discovery = None  # {"job", "status", "subscriptions", "result"} of the last tenant scan
        self.pool_assess = ThreadPoolExecutor(max_workers=4, thread_name_prefix="assess")
        self.pool_migrate = ThreadPoolExecutor(max_workers=2, thread_name_prefix="migrate")
        self.events = []      # append-only console log: {"seq", "time", "level", "source", "msg"}
        self.seq = 0
        self.log_lock = threading.Lock()

    def event(self, level: str, source: str, msg: str, kind: str = ""):
        with self.log_lock:
            self.seq += 1
            self.events.append({"seq": self.seq, "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                "level": level, "source": source, "msg": str(msg).rstrip(), "kind": kind})
            del self.events[:-LOG_MAX]


def format_event(e: dict) -> str:
    lines = e["msg"].splitlines() or [""]
    head = f"{e['time']} {e['level']:<5} [{e['source']}] {lines[0]}"
    return "\n".join([head] + ["    " + ln for ln in lines[1:]])


def create_app(state: State | None = None, token: str | None = None) -> Flask:
    app = Flask(__name__, template_folder=str(Path(__file__).parent / "templates"),
                static_folder=str(Path(__file__).parent / "static"))
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD
    S = state or State()
    TOKEN = token or secrets.token_urlsafe(24)
    app.config["VMMIG_STATE"], app.config["VMMIG_TOKEN"] = S, TOKEN

    # ------------------------------------------------------------------ helpers
    def guard(ack=True):
        if request.headers.get("X-VMMIG-Token") != TOKEN:
            abort(403, "bad token")
        if ack and not S.acknowledged:
            abort(409, "Confirm the warning first")

    def context():
        with S.lock:
            if S.ctx is None:
                st = S.settings
                subs = {}
                for line in (st.get("sub_map") or "").replace(";", "\n").splitlines():
                    k, _, v = line.partition("=")
                    if k.strip() and v.strip():
                        subs[k.strip()] = v.strip()
                S.ctx = Context(workdir=st["workdir"], dry_run=st["dry_run"], offline=st["mode"] == "offline",
                                tenant_id=st["tenant"] or None, sub_overrides=subs,
                                snapshot_rg=st["snapshot_rg"] or None, snapshot_sku=st["snapshot_sku"],
                                restore_point=st["restore_point"], echo=lambda *_: None)
            return S.ctx

    def load_previous_runs():
        """Re-attach the migration state saved in the workdir (survives a web-server restart)."""
        base = Path(S.settings.get("workdir") or "vmmig-runs")
        if not base.is_dir():
            return
        for k in S.order:
            if k in S.runs:
                continue
            r = S.rows[k]
            rg = (r.get("resource_group") or "*").lower()
            found = sorted(base.glob(f"*/{rg}/{r['name']}/state.json"), key=lambda p: p.stat().st_mtime)
            if found:
                try:
                    st = json.loads(found[-1].read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                # a failed run with no completed step changed nothing: do not resurface it
                if st.get("status") == "failed" and not st.get("done"):
                    continue
                st.setdefault("dir", str(found[-1].parent))
                S.runs[k] = st

    def new_job(kind, key, fn):
        jid = uuid.uuid4().hex[:10]
        job = {"id": jid, "kind": kind, "key": key, "vm": S.rows.get(key, {}).get("name"), "status": "queued",
               "log": [], "started": datetime.now().strftime("%H:%M:%S"), "result": None}

        src = f"{kind}{' ' + job['vm'] if job['vm'] else ''}"

        def echo(line, level=None):
            line = str(line)
            with S.lock:
                job["log"].append(line)
                del job["log"][:-400]
            lv, kind = classify(line)
            S.event(level or lv, src, line, kind)

        def run():
            job["status"] = "running"
            S.event("INFO", src, f"job {jid} started")
            try:
                job["result"] = fn(echo)
                job["status"] = "done"
                res = json.dumps(job["result"], default=str) if job["result"] is not None else ""
                S.event("INFO", src, f"job {jid} finished: done" + (f" - result: {res[:400]}{'...' if len(res) > 400 else ''}" if res else ""))
            except Exception as e:  # noqa: BLE001 - surfaced to the UI
                job["status"] = "error"
                with S.lock:
                    job["log"] += [f"ERROR: {type(e).__name__}: {e}", traceback.format_exc()[-1500:]]
                S.event("ERROR", src, f"job {jid} failed - {type(e).__name__}: {e}\n{traceback.format_exc().rstrip()}")
            finally:
                with S.lock:
                    S.busy.discard(key)
        with S.lock:
            S.jobs[jid] = job
            S.busy.add(key)
        (S.pool_migrate if kind in ("migrate", "rollback") else S.pool_assess).submit(run)
        return jid

    def row_view(k):
        r = S.rows[k]
        cs = sizes.get(r["size"])
        cands = []
        for c in r["candidates"]:
            s = sizes.get(c["size"])
            cands.append({"size": c["size"], "short": sizes.short(c["size"]), "labels": c["labels"],
                          "desc": f"{s.vcpu} vCPU / {s.mem_gb:g} GiB / temp {s.temp_gb or 0} GiB / {sizes.generation_label(c['size'])}" if s else ""})
        return {**{x: r.get(x) for x in ("key", "name", "subscription", "resource_group", "app", "cpu_peak", "mem_peak",
                                         "migration_status", "temp_disk", "location", "resource_id", "note", "power", "os_type")},
                "size": sizes.short(r["size"] or "?"),
                "size_desc": f"{cs.vcpu} vCPU / {cs.mem_gb:g} GiB / temp {cs.temp_gb or 0} GiB" if cs else "",
                "price_impact": discover.price_impact(r["size"], None, r.get("location")) if r.get("size") else None,
                "eol": discover.retirement(r["size"]) if r.get("size") else None,
                "candidates": cands, "assessment": S.assess.get(k), "run": S.runs.get(k), "busy": k in S.busy}

    # ------------------------------------------------------------------ errors -> console log
    @app.errorhandler(HTTPException)
    def http_error(e):
        if request.path.startswith("/api/"):
            S.event("ERROR" if e.code >= 500 else "WARN", "api", f"{request.method} {request.path} -> HTTP {e.code} {e.name}: {e.description}")
        return e

    @app.errorhandler(Exception)
    def unhandled(e):
        S.event("ERROR", "api", f"{request.method} {request.path} raised {type(e).__name__}: {e}\n{traceback.format_exc().rstrip()}")
        return jsonify(ok=False, error=f"{type(e).__name__}: {e} (details in the console log)"), 500

    @app.after_request
    def log_api_errors(resp):
        if request.path.startswith("/api/") and resp.is_json and resp.status_code != 500:
            d = resp.get_json(silent=True)
            if isinstance(d, dict) and d.get("ok") is False:
                S.event("ERROR" if resp.status_code >= 500 else "WARN", "api",
                        f"{request.method} {request.path} -> HTTP {resp.status_code}: {d.get('error') or 'failed'}")
        return resp

    @app.get("/api/log")
    def get_log():
        guard(ack=False)
        try:
            since = int(request.args.get("since", 0))
        except ValueError:
            since = 0
        with S.log_lock:
            ev = [e for e in S.events[-2000:] if e["seq"] > since] if since < S.seq else []
            return jsonify(events=ev, last=S.seq)

    @app.get("/api/log.txt")
    def get_log_txt():
        guard(ack=False)
        b, st = version.get(), S.settings
        head = [f"# VM modernization console log - downloaded {datetime.now():%Y-%m-%d %H:%M:%S}",
                f"# build {b.get('short')} ({b.get('date')}){' + local changes' if b.get('dirty') else ''}",
                f"# mode {st['mode']}{' DRY-RUN' if st['dry_run'] else ' LIVE CHANGES'}, tenant {st['tenant'] or '(default)'}, "
                f"{len(S.order)} VM(s) loaded{' from ' + S.filename if S.filename else ''}", ""]
        with S.log_lock:
            body = [format_event(e) for e in S.events]
        name = f"vmmig-console-{datetime.now():%Y%m%d-%H%M%S}.log"
        return Response("\n".join(head + body) + "\n", mimetype="text/plain",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    # ------------------------------------------------------------------ pages
    @app.get("/")
    def index():
        return render_template("index.html", token=TOKEN, banner=warning.HTML_BANNER, title=warning.WARNING_TITLE,
                               text=warning.WARNING_TEXT, phrase=warning.CONFIRM_PHRASE, build=version.get())

    @app.post("/api/ack")
    def ack():
        guard(ack=False)
        if (request.json or {}).get("phrase", "").strip().upper() != warning.CONFIRM_PHRASE:
            return jsonify(ok=False, error=f"Type exactly: {warning.CONFIRM_PHRASE}"), 400
        S.acknowledged = True
        return jsonify(ok=True)

    @app.get("/api/state")
    def get_state():
        guard(ack=False)
        with S.lock:
            return jsonify(acknowledged=S.acknowledged, settings=S.settings, filename=S.filename,
                           rows=[row_view(k) for k in S.order],
                           labels=sorted({lb for k in S.order for c in S.rows[k]["candidates"] for lb in c["labels"]}))

    @app.post("/api/settings")
    def settings():
        guard()
        body = request.json or {}
        with S.lock:
            if S.busy:
                return jsonify(ok=False, error="Jobs are running - wait before changing the settings"), 409
            st = S.settings
            for k in ("mode", "tenant", "workdir", "snapshot_rg", "snapshot_sku", "sub_map"):
                if k in body:
                    st[k] = str(body[k]).strip()
            for k in ("dry_run", "restore_point"):
                if k in body:
                    st[k] = bool(body[k])
            if st["mode"] not in ("offline", "live"):
                st["mode"] = "offline"
            if st["snapshot_sku"] not in ("Standard_LRS", "Standard_ZRS", "Premium_LRS"):
                st["snapshot_sku"] = "Standard_LRS"
            S.ctx = None
            info = {}
            if st["mode"] == "live":
                if not spreadsheet.is_guid(st["tenant"]):
                    return jsonify(ok=False, error="A tenant ID (GUID) is required in live mode"), 400
                acc = Az(dry_run=True, echo=None).try_("account", "show", default=None)
                if not acc or acc.get("tenantId", "").lower() != st["tenant"].lower():
                    return jsonify(ok=False, error=f"az CLI is not signed in to tenant {st['tenant']} - click 'az login' or run "
                                                   f"'az login --tenant {st['tenant']}' in a terminal"), 400
                info = {"user": acc["user"]["name"], "subscription": acc["name"]}
            return jsonify(ok=True, settings=st, account=info)

    @app.post("/api/login")
    def login():
        guard()
        t = (request.json or {}).get("tenant", "")
        if not spreadsheet.is_guid(t):
            return jsonify(ok=False, error="tenant ID (GUID) required"), 400
        subprocess.Popen([Az().exe, "login", "--tenant", t, "--only-show-errors", "-o", "none"])
        return jsonify(ok=True, message="A browser window opens for the sign-in; then click 'Apply settings' again.")

    @app.post("/api/upload")
    def upload():
        guard()
        f = request.files.get("file")
        if not f or not f.filename:
            return jsonify(ok=False, error="no file"), 400
        if not f.filename.lower().endswith((".xlsx", ".xlsm", ".csv", ".txt")):
            return jsonify(ok=False, error="Only .xlsx / .xlsm (same format as the Target Models file) or .csv/.txt (resource IDs)"), 400
        data = f.read()
        try:
            if f.filename.lower().endswith((".csv", ".txt")):
                import tempfile
                with tempfile.NamedTemporaryFile("wb", suffix=".csv", delete=False) as t:
                    t.write(data)
                rows = spreadsheet.load_resource_ids(t.name)
                Path(t.name).unlink(missing_ok=True)
            else:
                rows = spreadsheet.load_xlsx(io.BytesIO(data))
        except Exception as e:  # noqa: BLE001
            return jsonify(ok=False, error=f"Cannot read the file: {e}"), 400
        with S.lock:
            if S.busy:
                return jsonify(ok=False, error="Jobs are running"), 409
            S.rows = {r.key: r.to_dict() for r in rows}
            S.order = [r.key for r in rows]
            S.assess, S.runs, S.filename = {}, {}, f.filename
            load_previous_runs()
        return jsonify(ok=True, count=len(rows))

    @app.post("/api/assess")
    def assess():
        guard()
        body = request.json or {}
        targets = body.get("targets") or {}
        jobs, errors = [], []
        ctx = context()
        for k, t in targets.items():
            if k not in S.rows:
                continue
            t = sizes.norm(t)
            if not t:
                errors.append(f"{S.rows[k]['name']}: select a target size first")
                continue
            if k in S.busy:
                errors.append(f"{S.rows[k]['name']}: a job is already running")
                continue
            row = S.rows[k]

            def fn(echo, row=row, t=t, k=k):
                a = ctx.assess(row, t, echo=echo)
                with S.lock:
                    S.assess[k] = a
                return {"status": a["status"]}
            jobs.append(new_job("assess", k, fn))
        return jsonify(ok=True, jobs=jobs, errors=errors)

    def _confirm_ok(body, names):
        exp = names[0] if len(names) == 1 else f"MIGRATE {len(names)} VMS"
        return (body.get("confirm") or "").strip() == exp, exp

    @app.post("/api/migrate")
    def migrate():
        guard()
        body = request.json or {}
        keys = [k for k in body.get("keys") or [] if k in S.rows]
        targets = body.get("targets") or {}
        ctx = context()
        if ctx.offline:
            return jsonify(ok=False, error="Offline preview mode: switch to live mode (Settings) to migrate"), 400
        ok_keys, errors = [], []
        for k in keys:
            a = S.assess.get(k)
            t = sizes.norm(targets.get(k))
            if not a or a.get("status") != rules.GO:
                errors.append(f"{S.rows[k]['name']}: assessment is not GO")
            elif t and t != a.get("target"):
                errors.append(f"{S.rows[k]['name']}: target changed since the assessment - re-assess")
            elif k in S.busy:
                errors.append(f"{S.rows[k]['name']}: a job is already running")
            elif (S.runs.get(k) or {}).get("status") in ("running", "failed") and (S.runs.get(k) or {}).get("done"):
                errors.append(f"{S.rows[k]['name']}: the previous migration is '{S.runs[k]['status']}' - roll it back first "
                              f"(a new snapshot would capture the half-converted disks)")
            else:
                ok_keys.append(k)
        if not ok_keys:
            return jsonify(ok=False, error="; ".join(errors) or "nothing to migrate"), 400
        good, exp = _confirm_ok(body, [S.rows[k]["name"] for k in ok_keys])
        if not good:
            return jsonify(ok=False, error=f"Confirmation text must be exactly: {exp}", expected=exp), 400
        jobs = []
        for k in ok_keys:
            row, a = S.rows[k], S.assess[k]

            def fn(echo, row=row, a=a, k=k):
                st = ctx.migrate(row, a, ask=lambda q: True, echo=echo)
                with S.lock:
                    S.runs[k] = st
                return {"status": st.get("status"), "error": st.get("error"), "rollback_hint": st.get("rollback_hint")}
            jobs.append(new_job("migrate", k, fn))
        return jsonify(ok=True, jobs=jobs, errors=errors, dry_run=ctx.dry_run)

    @app.post("/api/rollback")
    def do_rollback():
        guard()
        body = request.json or {}
        k = body.get("key")
        if k not in S.rows:
            abort(404)
        name = S.rows[k]["name"]
        if (body.get("confirm") or "").strip() != name:
            return jsonify(ok=False, error=f"Type the VM name '{name}' to confirm the rollback"), 400
        run, a = S.runs.get(k), S.assess.get(k)
        if not run and not a:
            return jsonify(ok=False, error="No migration recorded for this VM"), 400
        ctx = context()
        if ctx.offline:
            return jsonify(ok=False, error="Offline preview mode"), 400
        sub, rg = (run or {}).get("sub") or a.get("subscription_id"), (run or {}).get("rg") or a.get("resource_group")
        mode = body.get("mode") if body.get("mode") in ("A", "B", "auto") else "auto"

        def fn(echo):
            st = ctx.rollback(sub, rg, name, mode, bool(body.get("restore_data")), echo=echo)
            with S.lock:
                S.runs[k] = {**(S.runs.get(k) or {}), **st}
            return {"status": st.get("status")}
        return jsonify(ok=True, jobs=[new_job("rollback", k, fn)])

    @app.get("/api/prices")
    def get_prices():
        """PAYG list prices of sizes in one region (public Azure Retail Prices API, cached 24 h)."""
        guard()
        region = request.args.get("region", "")
        currency = request.args.get("currency", "EUR")
        want = [sizes.norm(x) for x in request.args.get("sizes", "").split(",") if x.strip()][:60]
        if not region or not want:
            return jsonify(ok=False, error="region and sizes are required"), 400
        try:
            got = S.prices.get(region, want, currency)
        except Exception as e:  # noqa: BLE001 - network / API errors are shown in the UI
            return jsonify(ok=False, error=f"Azure Retail Prices API not reachable: {e}"), 502
        inc = {}
        for s in want:
            im = discover.impact(s, region)
            inc[s] = {"pct": im["regional_pct"], "legacy": discover.IMPACT_LEGACY in im["codes"]}
        return jsonify(ok=True, region=region, currency=currency.upper(), hours_per_month=pricing.HOURS_PER_MONTH,
                       source=pricing.SOURCE, prices=got, increase_2027=inc, effective_2027=discover.EFFECTIVE_2027)

    @app.get("/api/jobs")
    def jobs():
        guard(ack=False)
        since = request.args.get("since", "")
        with S.lock:
            out = [{**j, "log": j["log"][-60:]} for j in S.jobs.values()]
        out.sort(key=lambda j: j["started"], reverse=True)
        return jsonify(jobs=out[:200], since=since)

    # ------------------------------------------------------------------ tenant discovery (read-only)
    DISCOVER_KEY = "__discover__"

    @app.get("/api/subscriptions")
    def subscriptions():
        guard()
        try:
            subs = context().subscriptions()
        except Exception as e:  # noqa: BLE001
            return jsonify(ok=False, error=f"Cannot list subscriptions: {e}"), 400
        if not subs:
            t = S.settings.get("tenant")
            return jsonify(ok=False, error="No subscription visible - run 'az login'" + (f" --tenant {t}" if t else "")
                           + " (or set the tenant in Settings)"), 400
        return jsonify(ok=True, subscriptions=subs, tenant=S.settings.get("tenant") or None)

    @app.post("/api/discover")
    def start_discover():
        guard()
        body = request.json or {}
        subs = [str(s).strip() for s in body.get("subscriptions") or [] if str(s).strip()]
        if not subs:
            return jsonify(ok=False, error="Select at least one subscription"), 400
        bad = [s for s in subs if not spreadsheet.is_guid(s)]
        if bad:
            return jsonify(ok=False, error=f"Not a subscription ID: {', '.join(bad)}"), 400
        check = bool(body.get("check_skus"))
        with S.lock:
            if DISCOVER_KEY in S.busy:
                return jsonify(ok=False, error="A discovery scan is already running"), 409
        ctx = context()
        disc = {"job": None, "status": "running", "subscriptions": subs, "check_skus": check, "result": None,
                "started": datetime.now().strftime("%H:%M:%S")}

        def fn(echo):
            try:
                res = ctx.discover(subs, check_skus=check, echo=echo)
            except Exception:
                disc["status"] = "error"
                raise
            with S.lock:
                disc["result"], disc["status"] = res, "done"
            s = res["summary"]
            echo(f"discovery: {s['vms']} VM(s), {s['impacted']} price impacted, {s['eol']} with an end of life, "
                 f"{s['modernize']} to modernize")
            return {"vms": s["vms"], "impacted": s["impacted"], "eol": s["eol"], "modernize": s["modernize"]}
        with S.lock:
            S.discovery = disc
        disc["job"] = new_job("discover", DISCOVER_KEY, fn)
        return jsonify(ok=True, job=disc["job"])

    @app.get("/api/discovery")
    def get_discovery():
        guard(ack=False)
        with S.lock:
            d = S.discovery
            if not d:
                return jsonify(discovery=None)
            job = S.jobs.get(d["job"]) or {}
            return jsonify(discovery={**{k: v for k, v in d.items()}, "log": job.get("log", [])[-15:]})

    @app.get("/api/discovery.csv")
    def discovery_csv():
        guard(ack=False)
        import csv
        with S.lock:
            res = (S.discovery or {}).get("result")
        if not res:
            return jsonify(ok=False, error="Run a discovery first"), 404
        only = request.args.get("impacted") == "1"
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(discover.CSV_HEADER)
        w.writerows(discover.csv_rows([r for r in res["rows"] if r.get("modernize", r["impacted"]) or not only]))
        return app.response_class(buf.getvalue(), mimetype="text/csv",
                                  headers={"Content-Disposition": "attachment; filename=vmmig_discovery.csv"})

    @app.post("/api/discovery/load")
    def discovery_load():
        guard()
        body = request.json or {}
        with S.lock:
            res = (S.discovery or {}).get("result")
            if not res:
                return jsonify(ok=False, error="Run a discovery first"), 400
            if S.busy:
                return jsonify(ok=False, error="Jobs are running"), 409
            ids = {i.lower() for i in body.get("ids") or []}
            rows = [r for r in res["rows"] if r["id"].lower() in ids] if ids else res["rows"]
            rows = discover.to_vmrows(rows, only_impacted=bool(body.get("only_impacted", not ids)))
            # keep keys unique / stable across reloads
            for i, r in enumerate(rows, start=1):
                r.key = f"d{i}"
            if not rows:
                return jsonify(ok=False, error="No (non-VMSS) VM to load" + (" - none is impacted by the price changes nor has an end of life" if body.get("only_impacted", not ids) else "")), 400
            S.rows = {r.key: r.to_dict() for r in rows}
            S.order = [r.key for r in rows]
            S.assess, S.runs, S.filename = {}, {}, "tenant discovery"
        return jsonify(ok=True, count=len(rows))

    @app.get("/api/report.csv")
    def report():
        guard(ack=False)
        import csv
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(["VM", "Power state", "Current", "Target", "Status", "Path", "Reasons", "Alternative", "Alternative reason", "Migration",
                    "Price impact Feb-2027", "Price impact details", "End of life (current)", "End of life (target)"])
        with S.lock:
            for k in S.order:
                a = S.assess.get(k) or {}
                reasons = " | ".join(i["message"] for x in ("blockers", "actions", "incomplete") for i in a.get(x) or [])
                w.writerow([S.rows[k]["name"], a.get("power_state") or S.rows[k].get("power") or "", S.rows[k]["size"], a.get("target"), a.get("status"), a.get("path"), reasons,
                            a.get("alternative"), a.get("alternative_reason"), (S.runs.get(k) or {}).get("status"),
                            "+".join((a.get("price_impact") or {}).get("codes") or []),
                            (a.get("price_impact") or {}).get("summary"),
                            ((a.get("end_of_life") or {}).get("current") or {}).get("date"),
                            ((a.get("end_of_life") or {}).get("target") or {}).get("date")])
        return app.response_class(buf.getvalue(), mimetype="text/csv",
                                  headers={"Content-Disposition": "attachment; filename=vmmig_assessment.csv"})

    @app.get("/api/report.pdf")
    def report_pdf():
        guard(ack=False)
        from vmmig import pdf_report
        with S.lock:
            if not S.assess:
                return jsonify(ok=False, error="Assess at least one VM before exporting the report"), 400
            keys = list(S.order)
            rows = {k: dict(S.rows[k]) for k in keys}
            assess = {k: S.assess[k] for k in keys if k in S.assess}
            runs = {k: S.runs[k] for k in keys if k in S.runs}
            d = S.discovery or {}
            disc = d.get("result") if d.get("status") == "done" else None
            source = S.filename
        data = pdf_report.build_pdf(assess, rows=rows, runs=runs, discovery=disc, meta={"source": source})
        return app.response_class(data, mimetype="application/pdf",
                                  headers={"Content-Disposition": "attachment; filename=vmmig_assessment.pdf"})

    return app


def main():
    ap = argparse.ArgumentParser(description="vmmig local web UI")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--workdir", default="vmmig-runs")
    a = ap.parse_args()
    warning.banner()
    print("The web UI also asks you to confirm this warning before anything can be done.")
    st = State()
    st.settings["workdir"] = a.workdir
    app = create_app(st)
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if probe.connect_ex(("127.0.0.1", a.port)) == 0:
            # On Windows a second server could silently share the port and requests would hit the old one.
            raise SystemExit(f"Port {a.port} is already in use (another instance of the web UI?). Stop it or use --port.")
    print(f"Open http://127.0.0.1:{a.port}  (local only - do not expose this port)")
    app.run(host="127.0.0.1", port=a.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
