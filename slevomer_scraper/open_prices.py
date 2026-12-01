"""Ceny z Open Prices (prices.openfoodfacts.org) — otevřená databáze cen od lidí, licence ODbL.

Bereme jen ceny v Kč u produktů s čárovým kódem (typ PRODUCT). Server je spáruje s produkty podle EAN
(neznámé dohledá v Open Food Facts) a s prodejnou podle OpenStreetMap ID. Do Open Prices nic neposíláme
(rozhodnutí 2026-11-30). Stahuje se celé (cen v Kč je zatím málo), server duplicity přeskočí.

Spuštění:  python -m slevomer_scraper.open_prices [--dry-run] [--max-pages N]
"""
from __future__ import annotations

import argparse
import sys
import time

from .api import SlevomerApi
from .leaflets import net

API = "https://prices.openfoodfacts.org/api/v1/prices"
PAGE = 100


def fetch(max_pages: int) -> list[dict]:
    out: list[dict] = []
    for page in range(1, max_pages + 1):
        d = net.get_json(f"{API}?currency=CZK&size={PAGE}&page={page}&order_by=-created", timeout=60)
        items = d.get("items") or []
        for p in items:
            if p.get("type") != "PRODUCT" or not p.get("product_code") or p.get("currency") != "CZK":
                continue
            loc = p.get("location") or {}
            out.append({
                "id": p["id"],
                "code": p["product_code"],
                "price": p.get("price"),
                "price_without_discount": p.get("price_without_discount"),
                "discounted": bool(p.get("price_is_discounted")),
                "date": p.get("date"),
                "osm_type": p.get("location_osm_type") or loc.get("osm_type"),
                "osm_id": p.get("location_osm_id") or loc.get("osm_id"),
                "brand": loc.get("osm_brand"),
                "shop": loc.get("osm_name"),
            })
        pages = int(d.get("pages") or 0)
        if not items or page >= pages:
            break
        time.sleep(1)   # slušné tempo
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-pages", type=int, default=200)
    a = ap.parse_args()
    items = fetch(a.max_pages)
    print(f"Open Prices: {len(items)} cen v Kč s čárovým kódem")
    if a.dry_run:
        for it in items[:5]:
            print(it)
        return 0
    api = SlevomerApi()
    tot = {"saved": 0, "skipped": 0, "unknown": 0}
    for i in range(0, len(items), 40):
        r = api.post("/v1/ingest/open_prices", {"items": items[i:i + 40]})
        for k in tot:
            tot[k] += int(r.get(k) or 0)
    print(f"  uloženo {tot['saved']}, už známé/neplatné {tot['skipped']}, produkt nenalezen {tot['unknown']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
