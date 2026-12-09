"""Pay-as-you-go (PAYG) VM list prices from the public Azure Retail Prices API (no sign-in needed).

https://learn.microsoft.com/rest/api/cost-management/retail-prices/azure-retail-prices
Prices are the public list prices (no discount, reservation, savings plan or Azure Hybrid Benefit).
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API = "https://prices.azure.com/api/retail/prices"
SOURCE = "https://learn.microsoft.com/rest/api/cost-management/retail-prices/azure-retail-prices"
CURRENCIES = ("EUR", "USD", "GBP", "CHF", "SEK", "NOK", "DKK", "JPY", "AUD", "CAD", "INR", "BRL")
HOURS_PER_MONTH = 730
TTL = 24 * 3600
BATCH = 12


def pick(items: list[dict], now: str | None = None) -> dict:
    """{size: {"linux": $/h, "windows": $/h}} from Retail Prices items (PAYG only, latest price in effect)."""
    now = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    best: dict = {}
    for i in items:
        sku, name, prod = i.get("armSkuName") or "", i.get("skuName") or "", i.get("productName") or ""
        if (i.get("type") or i.get("priceType")) != "Consumption" or "Spot" in name or "Low Priority" in name:
            continue
        if "Cloud Services" in prod or "Dedicated Host" in prod or (i.get("unitOfMeasure") or "") != "1 Hour":
            continue
        eff = i.get("effectiveStartDate") or ""
        if eff > now:
            continue
        os_ = "windows" if prod.rstrip().endswith("Windows") else "linux"
        cur = best.setdefault(sku.lower(), {}).get(os_)
        if cur is None or eff > cur[1]:
            best[sku.lower()][os_] = (float(i["retailPrice"]), eff)
    return {k: {o: v[0] for o, v in d.items()} for k, d in best.items()}


class Prices:
    def __init__(self, fetch=None):
        self.fetch = fetch or self._http
        self.cache: dict = {}  # (region, currency, size) -> (time, {"linux", "windows"} | None)
        self.lock = threading.Lock()

    @staticmethod
    def _http(url: str) -> dict:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "vmmig"}), timeout=30) as r:
            return json.load(r)

    def _query(self, region: str, currency: str, sizes: list[str]) -> list[dict]:
        flt = (f"serviceName eq 'Virtual Machines' and priceType eq 'Consumption' and armRegionName eq '{region}' and ("
               + " or ".join(f"armSkuName eq '{s}'" for s in sizes) + ")")
        url = f"{API}?currencyCode='{currency}'&$filter=" + urllib.parse.quote(flt)
        items = []
        while url:
            d = self.fetch(url)
            items += d.get("Items") or []
            url = d.get("NextPageLink")
        return items

    def get(self, region: str, sizes: list[str], currency: str = "EUR") -> dict:
        """{size: {"linux": p, "windows": p} | None (no PAYG price in this region)}; raises on network errors."""
        region, currency = (region or "").lower().replace(" ", ""), (currency or "EUR").upper()
        if currency not in CURRENCIES:
            raise ValueError(f"unsupported currency {currency}")
        sizes = sorted({s for s in sizes if s and all(c.isalnum() or c == "_" for c in s)})
        now, out, missing = time.time(), {}, []
        with self.lock:
            for s in sizes:
                hit = self.cache.get((region, currency, s.lower()))
                if hit and now - hit[0] < TTL:
                    out[s] = hit[1]
                else:
                    missing.append(s)
        for i in range(0, len(missing), BATCH):
            chunk = missing[i:i + BATCH]
            found = pick(self._query(region, currency, chunk))
            with self.lock:
                for s in chunk:
                    out[s] = found.get(s.lower())
                    self.cache[(region, currency, s.lower())] = (now, out[s])
        return out


__all__ = ["Prices", "pick", "API", "SOURCE", "CURRENCIES", "HOURS_PER_MONTH"]
