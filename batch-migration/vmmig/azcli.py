"""Thin wrapper around the Azure CLI (`az`). Every call is logged; mutating calls honour dry-run."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone

from . import warning


class AzError(RuntimeError):
    def __init__(self, cmd, code, stderr):
        super().__init__(f"az {' '.join(cmd[:4])}... failed ({code}): {stderr.strip()[:800]}")
        self.cmd, self.code, self.stderr = cmd, code, stderr


# The request never reached Azure: safe to retry, even for mutating commands.
_PRECONNECT_ERRORS = ("name resolution", "failed to resolve", "getaddrinfo failed", "name or service not known",
                      "nodename nor servname", "failed to establish a new connection", "connecttimeout",
                      "connection to login.microsoftonline.com timed out", "connection refused",
                      "network is unreachable", "no route to host")
# The request may have reached Azure: retried for read-only commands only.
_NETWORK_ERRORS = _PRECONNECT_ERRORS + ("connection aborted", "connection reset", "remotedisconnected",
                                        "read timed out", "max retries exceeded", "temporarily unavailable")
RETRY_DELAYS = (15, 30, 60, 120, 120)


def transient_kind(stderr: str):
    s = (stderr or "").lower()
    if any(k in s for k in _PRECONNECT_ERRORS):
        return "preconnect"
    if any(k in s for k in _NETWORK_ERRORS):
        return "network"
    return None


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Az:
    """`az` runner.

    dry_run=True  -> read-only commands run normally, mutating commands are only printed/logged.
    """

    def __init__(self, dry_run: bool = True, log_file: str | None = None, echo=print):
        self.dry_run = dry_run
        self.exe = shutil.which("az") or shutil.which("az.cmd") or "az"
        self.argv0 = [self.exe]
        # On Windows az is a .cmd file: cmd.exe would re-parse arguments (&, |, ^, % in --query / --set values).
        # Call the bundled Python directly, exactly like az.cmd does.
        if os.name == "nt" and self.exe.lower().endswith(".cmd"):
            py = os.path.normpath(os.path.join(os.path.dirname(self.exe), "..", "python.exe"))
            if os.path.exists(py):
                self.argv0 = [py, "-IBm", "azure.cli"]
        self.log_file = log_file
        self.echo = echo or (lambda *_: None)
        self._lock = threading.Lock()
        self.retry_delays = RETRY_DELAYS

    def log(self, msg: str):
        line = f"{now()} {msg}"
        if self.log_file:
            with self._lock, open(self.log_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        self.echo(line)

    def __call__(self, *args, mutating: bool = False, subscription: str | None = None, parse=True,
                 timeout: int = 1800, quiet_errors: bool = False, describe: str = ""):
        cmd = [str(a) for a in args]
        if subscription and "--subscription" not in cmd and cmd[:1] not in (["account"], ["login"], ["graph"]):
            cmd += ["--subscription", subscription]
        if parse and "-o" not in cmd and "--output" not in cmd:
            cmd += ["-o", "json"]
        cmd += ["--only-show-errors"]
        pretty = "az " + " ".join(shlex.quote(c) for c in cmd)
        if mutating and self.dry_run:
            self.log(f"[DRY-RUN] {describe + ': ' if describe else ''}{pretty}")
            return None
        self.log(f"{'[CHANGE] ' if mutating else '[read] '}{describe + ': ' if describe else ''}{pretty}")
        t0 = time.time()
        for attempt, delay in enumerate((*self.retry_delays, None), 1):
            p = subprocess.run(self.argv0 + cmd, capture_output=True, text=True, timeout=timeout,
                               encoding="utf-8", errors="replace", env={**os.environ, "AZ_INSTALLER": os.environ.get("AZ_INSTALLER", "MSI")})
            if p.returncode == 0 or delay is None:
                break
            kind = transient_kind(p.stderr)
            if kind is None or (mutating and kind != "preconnect"):
                break
            self.log(f"   -> network error (attempt {attempt}/{len(self.retry_delays) + 1}), retrying in {delay}s: "
                     f"{p.stderr.strip().splitlines()[-1][:200] if p.stderr.strip() else ''}")
            time.sleep(delay)
        if p.returncode != 0:
            if not quiet_errors:
                self.log(f"   -> ERROR rc={p.returncode} {p.stderr.strip()[:600]}")
            else:
                err = [ln for ln in p.stderr.strip().splitlines() if ln.strip()]
                self.log(f"   -> failed rc={p.returncode} (handled by the caller): {err[-1][:300] if err else ''}")
            raise AzError(cmd, p.returncode, p.stderr)
        if mutating:
            self.log(f"   -> OK ({time.time() - t0:.0f}s)")
        out = p.stdout.strip()
        if not parse:
            return out
        return json.loads(out) if out else None

    def try_(self, *args, default=None, **kw):
        try:
            return self(*args, quiet_errors=True, **kw)
        except (AzError, json.JSONDecodeError, subprocess.TimeoutExpired):
            return default

    def run_command(self, rg, vm, script_text: str, windows: bool, subscription=None, mutating=False,
                    describe="run-command", heartbeat=60, timeout=5400):
        """Run a guest script through az vm run-command invoke and return the VMMIG_JSON payload."""
        cid = "RunPowerShellScript" if windows else "RunShellScript"
        suffix = ".ps1" if windows else ".sh"
        fd, path = tempfile.mkstemp(prefix="vmmig_", suffix=suffix)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(script_text)
        stop = threading.Event()

        def beat():
            t0 = time.time()
            while not stop.wait(heartbeat):
                self.log(f"   ... {vm}: {describe} still running in the guest ({int(time.time() - t0)}s) - do not interrupt")

        th = threading.Thread(target=beat, daemon=True)
        if not (mutating and self.dry_run):
            th.start()
        try:
            res = self("vm", "run-command", "invoke", "-g", rg, "-n", vm, "--command-id", cid,
                       "--scripts", "@" + path, subscription=subscription, mutating=mutating,
                       describe=describe, timeout=timeout)
        finally:
            stop.set()
            try:
                os.remove(path)
            except OSError:
                pass
        if res is None:
            return None
        msg = "\n".join(v.get("message", "") for v in res.get("value", []))
        return parse_vmmig_json(msg)


def parse_vmmig_json(msg: str):
    for line in (msg or "").splitlines():
        line = line.strip()
        if line.startswith("VMMIG_JSON="):
            try:
                return json.loads(line[len("VMMIG_JSON="):])
            except json.JSONDecodeError:
                return {"ok": False, "errors": ["unparseable guest output"], "raw": line[:2000]}
    return {"ok": False, "errors": ["no VMMIG_JSON line in guest output"], "raw": (msg or "")[-2000:]}


__all__ = ["Az", "AzError", "parse_vmmig_json", "warning", "now"]
