"""Recepty pro „Recepty z akcí týdne“ — jen odkaz (rozhodnutí 2026-11-30).

Ukládáme název receptu, suroviny (kvůli spárování s akcemi), dobu přípravy a adresu. Postup ani fotky
nepřebíráme — uživatel recept otevře na původním webu.

Zdroje ověřené 2026-11-30 (robots.txt + podmínky):
- Kuchyně Lidl (kuchynelidlu.cz): robots.txt zakazuje jen účet a parametry, podmínky automatizované
  čtení výslovně nezakazují, stránky mají strukturovaná data schema.org/Recipe; ~2 900 receptů.
Vynecháno: recepty.cz, apetitonline.cz, toprecepty.cz (podmínky zakazují šíření obsahu), weby
s ochranou proti robotům. Server zdroj umí vypnout a smazat (admin → Recepty).

Spuštění:  python -m slevomer_scraper.recipes [--limit N] [--minutes M] [--dry-run]
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
import time

from .api import SlevomerApi
from .leaflets import net

SOURCES = {
    "kuchynelidlu": {"sitemap": "https://kuchynelidlu.cz/sitemap-recipes.xml", "host": "kuchynelidlu.cz"},
}
DELAY = 1.5


def sitemap_urls(src: dict) -> list[str]:
    xml = net.get_text(src["sitemap"], timeout=90)
    urls = [html.unescape(u).strip() for u in re.findall(r"<loc>([^<]+)</loc>", xml)]
    return [u for u in dict.fromkeys(urls) if f"//{src['host']}/" in u or f"//www.{src['host']}/" in u]


def _minutes(iso: str | None) -> int | None:
    """ISO 8601 doba (PT1H20M) → minuty."""
    if not iso or not isinstance(iso, str):
        return None
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?", iso)
    if not m:
        return None
    d, h, mi = (int(x) if x else 0 for x in m.groups())
    total = d * 1440 + h * 60 + mi
    return total or None


def parse_recipe(url: str, page: str) -> dict | None:
    for raw in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        nodes = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for n in nodes:
            if not isinstance(n, dict):
                continue
            t = n.get("@type")
            if t != "Recipe" and not (isinstance(t, list) and "Recipe" in t):
                continue
            ingr = [re.sub(r"\s+", " ", html.unescape(str(x))).strip() for x in (n.get("recipeIngredient") or []) if str(x).strip()]
            title = re.sub(r"\s+", " ", html.unescape(str(n.get("name") or ""))).strip()
            if not title or len(ingr) < 2:
                return None
            cat = n.get("recipeCategory")
            if isinstance(cat, list):
                cat = cat[0] if cat else None
            yld = n.get("recipeYield")
            if isinstance(yld, list):
                yld = yld[0] if yld else None
            return {"url": url, "title": title[:200], "ingredients": ingr[:40], "total_minutes": _minutes(n.get("totalTime")),
                    "servings": str(yld)[:40] if yld else None, "category": str(cat)[:64] if cat else None}
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=600, help="max. receptů za běh")
    ap.add_argument("--minutes", type=int, default=40)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    api = None if a.dry_run else SlevomerApi()
    t0 = time.time()
    total = 0
    for source, src in SOURCES.items():
        known = {} if a.dry_run else (api.post("/v1/ingest/recipes/known", {"source": source}).get("seen") or {})
        if not a.dry_run and api is not None and known.get("__disabled__"):
            print(f"{source}: vypnuto v adminu")
            continue
        try:
            urls = sitemap_urls(src)
        except net.Blocked as e:
            print(f"{source}: zdroj odmítl přístup ({e}) — neobcházíme", file=sys.stderr)
            continue
        # Nové recepty napřed, pak nejdéle neviděné (obnova jednou za ~měsíc).
        cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 30 * 86400))
        todo = [u for u in urls if u not in known] + sorted([u for u in urls if u in known and known[u] < cutoff], key=lambda u: known[u])
        print(f"{source}: {len(urls)} v mapě webu, {len(todo)} ke stažení")
        batch: list[dict] = []
        for url in todo[: a.limit]:
            if time.time() - t0 > a.minutes * 60:
                break
            try:
                page = net.get_text(url, timeout=30)
            except net.Blocked as e:
                print(f"{source}: zablokováno ({e}) — končím", file=sys.stderr)
                break
            except Exception as e:  # noqa: BLE001 — jedna stránka nesmí shodit běh
                print(f"  chyba {url}: {e}", file=sys.stderr)
                time.sleep(DELAY)
                continue
            r = parse_recipe(url, page)
            if r:
                batch.append(r)
                total += 1
            if len(batch) >= 50:
                if a.dry_run:
                    print(json.dumps(batch[0], ensure_ascii=False)[:300])
                else:
                    print(" ", api.post("/v1/ingest/recipes", {"source": source, "items": batch}))
                batch = []
            time.sleep(DELAY)
        if batch:
            if a.dry_run:
                print(json.dumps(batch[0], ensure_ascii=False)[:300])
            else:
                print(" ", api.post("/v1/ingest/recipes", {"source": source, "items": batch}))
    print(f"hotovo: {total} receptů")
    return 0


if __name__ == "__main__":
    sys.exit(main())
