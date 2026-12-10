"""Shared service layer used by both the CLI and the web UI."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from . import discover, rules, sizes
from .azcli import Az, AzError
from .collect import SkuCache, SubscriptionResolver, collect, facts_offline, resolve_vm
from .migrate import Migrator, StepFailed, public_facts, rollback, vm_dir


class Context:
    def __init__(self, workdir="vmmig-runs", dry_run=True, offline=False, tenant_id=None, sub_overrides=None,
                 rg_override=None, snapshot_rg=None, snapshot_sku="Standard_LRS", restore_point=False, echo=print):
        self.workdir = str(Path(workdir).resolve())
        Path(self.workdir).mkdir(parents=True, exist_ok=True)
        self.offline, self.dry_run = offline, dry_run
        self.tenant_id, self.rg_override = tenant_id, rg_override
        self.echo = echo
        self.az = Az(dry_run=dry_run, log_file=str(Path(self.workdir) / "vmmig.log"), echo=echo)
        self.snapshot_rg, self.snapshot_sku, self.restore_point = snapshot_rg, snapshot_sku, restore_point
        self.skus = SkuCache(self.az)
        self._resolver = None
        self._sub_overrides = sub_overrides or {}

    def new_az(self, echo=None, log_file=None):
        return Az(dry_run=self.dry_run, log_file=log_file or str(Path(self.workdir) / "vmmig.log"),
                  echo=echo or self.echo)

    @property
    def resolver(self):
        if self._resolver is None:
            self._resolver = SubscriptionResolver(self.az, self.tenant_id, self._sub_overrides)
        return self._resolver

    def account(self):
        return self.az.try_("account", "show", default=None)

    def assess(self, row: dict, target: str, echo=None) -> dict:
        target = sizes.norm(target)
        if self.offline:
            f = facts_offline(row)
            a = rules.decide(f, target, row)
            a["provisional"] = True
            a["errors"] = f["errors"]
            return a
        az = self.new_az(echo)
        r = SimpleNamespace(name=row["name"], subscription=row.get("subscription"),
                            resource_group=row.get("resource_group"), resource_id=row.get("resource_id"))
        skus = self.skus
        skus.az = az
        try:
            sub, rg = resolve_vm(az, self.resolver, r, self.rg_override)
            f = collect(az, sub, rg, row["name"], skus, target=target, run_guest=True)
        except (AzError, LookupError) as e:
            return {"vm": row["name"], "target": target, "status": rules.INCOMPLETE, "path": None, "flags": {},
                    "blockers": [], "actions": [], "warnings": [], "info": [], "plan": [],
                    "incomplete": [{"kind": "incomplete", "code": "AZURE", "message": str(e)[:600]}],
                    "alternative": None, "alternative_reason": None, "errors": [str(e)[:600]],
                    "current_size": row.get("size"),
                    "price_impact": discover.price_impact(row.get("size"), target, row.get("location")),
                    "end_of_life": discover.end_of_life(row.get("size"), target),
                    "load": {"reason": "assessment failed before the metrics could be read"}}
        a = rules.decide(f, target, row)
        a["errors"] = f.get("errors")
        d = vm_dir(self.workdir, sub, rg, row["name"])
        (d / "assessment.json").write_text(json.dumps(a, indent=2, default=str), encoding="utf-8")
        (d / "facts.json").write_text(json.dumps(public_facts(f), indent=2, default=lambda o: getattr(o, "__dict__", str(o))),
                                      encoding="utf-8")
        return a

    def migrate(self, row: dict, assessment: dict, ask=lambda q: True, echo=None) -> dict:
        if self.offline:
            raise StepFailed("Offline preview mode: migration is disabled")
        if assessment.get("status") != rules.GO:
            raise StepFailed(f"Assessment status is {assessment.get('status')} - migration refused")
        m = Migrator(self.new_az(echo), self.workdir, self.snapshot_rg, self.snapshot_sku, self.restore_point)
        m.skus = self.skus
        self.skus.az = m.az
        return m.migrate(row, assessment["subscription_id"], assessment["resource_group"], row["name"],
                         assessment["target"], assessment, ask=ask)

    def subscriptions(self, echo=None) -> list:
        return discover.list_subscriptions(self.new_az(echo), self.tenant_id)

    def discover(self, subscription_ids: list, check_skus=False, echo=None) -> dict:
        """Read-only tenant scan (works in offline and live mode: it only needs `az login`)."""
        az = self.new_az(echo)
        names = {s["id"]: s["name"] for s in discover.list_subscriptions(az, self.tenant_id)}
        unknown = [s for s in subscription_ids if s not in names]
        if unknown:
            raise LookupError(f"subscription(s) not visible in tenant {self.tenant_id or '(current)'}: {', '.join(unknown)}")
        return discover.discover(az, list(subscription_ids), names, check_skus=check_skus, skus=SkuCache(az))

    def vm_dir(self, sub, rg, name):
        return vm_dir(self.workdir, sub, rg, name)

    def rollback(self, sub, rg, name, mode="auto", restore_data=False, echo=None):
        return rollback(self.new_az(echo), str(vm_dir(self.workdir, sub, rg, name)), mode, restore_data)
