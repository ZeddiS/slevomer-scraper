"""Import produktů prodávaných v ČR z Open Food Facts a sesterských databází → Slevoměr API.

Rozsah (rozhodnutí 2026-11-29 „maximum produktů z ČR“):
* Open Food Facts: štítek země ČR **nebo** český čárový kód (859…) **nebo** obal v češtině
  (lang:cs) **nebo** Slovensko (štítek SK / kód 858…) — vyhledávání search.openfoodfacts.org
  (Elasticsearch, max 10 000 výsledků na dotaz → dotaz se dělí podle prefixu kódu).
* Open Products / Beauty / Pet Food Facts (drogerie, kosmetika, domácnost, krmiva): jejich
  API v2 search podle země ČR a SK.
* Vyhledávací index OFF u zhruba třetiny produktů fotku neuvádí, i když ji produkt má → server
  vrátí kódy bez fotky a ty se dohledají v produktovém API (max. 100 dotazů/min dle pravidel OFF).

    python -m slevomer_scraper.off_products              # vše a nahrát
    python -m slevomer_scraper.off_products --limit 300  # jen prvních N (test)
    python -m slevomer_scraper.off_products --only opf   # jen jeden zdroj (off, opf, obf, opff)

Data © přispěvatelé Open Food Facts a sesterských projektů, ODbL; obrázky CC BY-SA.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from .api import SlevomerApi

SEARCH = "https://search.openfoodfacts.org/search"
UA = "SlevomerScraper/0.3 (+https://slevy.zeddis.xyz)"
FIELDS = ("code,product_name,product_name_cs,generic_name_cs,brands,quantity,product_quantity,product_quantity_unit,"
          "categories,image_front_url,nutriscore_grade,nova_group,allergens,labels,"
          "ingredients_text_cs,ingredients_text,nutriments,countries")
QUERY = ('(countries:"en:czech-republic" OR code:859* OR lang:cs OR countries:"en:slovakia" OR code:858*)')
# Vyhledávací index pole přejmenoval (2026-11: countries_tags → countries …); server a produktové API
# pracují dál s *_tags, proto se výsledky vracejí ve starém tvaru.
RENAMED = {"categories": "categories_tags", "allergens": "allergens_tags", "labels": "labels_tags", "countries": "countries_tags"}
PAGE = 100
BATCH = 250
PAUSE = 1.0   # slušnost vůči OFF
SISTERS = {   # zdroj: (doména, výchozí kategorii přidělí server podle zdroje)
    "opf": "world.openproductsfacts.org",
    "obf": "world.openbeautyfacts.org",
    "opff": "world.openpetfoodfacts.org",
}
SISTER_FIELDS = ("code,product_name,product_name_cs,generic_name_cs,brands,quantity,product_quantity,product_quantity_unit,"
                 "categories_tags,image_front_url,countries_tags,ingredients_text_cs,ingredients_text")
PRODUCT_API = {"off": "world.openfoodfacts.org", **SISTERS}


def _get_json(url: str, tries: int = 5) -> dict:
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {}
            print(f"  HTTP {e.code} ({url[:80]}…), zkouším znovu…", flush=True)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            print(f"  chyba ({e}), zkouším znovu…", flush=True)
        time.sleep(5 * (attempt + 1))
    raise RuntimeError("zdroj nedostupný: " + url[:80])


def search(q: str, page: int, page_size: int = PAGE, fields: str = FIELDS) -> dict:
    url = SEARCH + "?" + urllib.parse.urlencode({"q": q, "page": page, "page_size": page_size, "fields": fields, "langs": "cs"})
    res = _get_json(url)
    for hit in res.get("hits") or []:
        for new, old in RENAMED.items():
            if new in hit and old not in hit:
                hit[old] = hit.pop(new)
    return res


def partitions(prefix: str = "") -> list[str]:
    """Prefixy kódů tak, aby každý dotaz měl < 9 000 výsledků."""
    q = QUERY + (f" AND code:{prefix}*" if prefix else "")
    count = search(q, 1, 1, "code").get("count", 0)
    time.sleep(PAUSE)
    if count == 0:
        return []
    if count < 9000 or len(prefix) >= 6:
        return [prefix]
    out: list[str] = []
    for d in "0123456789":
        out += partitions(prefix + d)
    return out


def fetch_off(limit: int | None = None):
    for prefix in partitions():
        q = QUERY + (f" AND code:{prefix}*" if prefix else "")
        page = 1
        while True:
            res = search(q, page)
            hits = res.get("hits") or []
            print(f"  OFF prefix {prefix or '*'} strana {page}/{res.get('page_count')}: {len(hits)}", flush=True)
            for h in hits:
                h["source"] = "off"
                yield h
                if limit is not None:
                    limit -= 1
                    if limit <= 0:
                        return
            if not hits or page >= (res.get("page_count") or 0):
                break
            page += 1
            time.sleep(PAUSE)


def fetch_sister(src: str, limit: int | None = None):
    host = SISTERS[src]
    seen: set[str] = set()
    for country in ("en:czech-republic", "en:slovakia"):
        page = 1
        while True:
            url = f"https://{host}/api/v2/search?" + urllib.parse.urlencode(
                {"countries_tags": country, "page": page, "page_size": PAGE, "fields": SISTER_FIELDS, "lc": "cs"})
            res = _get_json(url)
            prods = res.get("products") or []
            print(f"  {src} {country} strana {page}: {len(prods)}", flush=True)
            for p in prods:
                if p.get("code") in seen:
                    continue
                seen.add(p.get("code"))
                p["source"] = src
                yield p
                if limit is not None:
                    limit -= 1
                    if limit <= 0:
                        return
            if len(prods) < PAGE:
                break
            page += 1
            time.sleep(6)   # API v2 search: max. 10 dotazů za minutu


def image_from_product(p: dict, host: str) -> str | None:
    """Fotka produktu: vybraná přední, jinak první nahraná (produkty bez vybrané přední fotky)."""
    if p.get("image_front_url"):
        return p["image_front_url"]
    imgs = [k for k in (p.get("images") or {}) if str(k).isdigit()]
    code = str(p.get("code") or "")
    if not imgs or not code:
        return None
    path = "/".join(re.match(r"^(\d{3})(\d{3})(\d{3})(\d*)$", code).groups()) if len(code) > 8 else code
    return f"https://{host.replace('world.', 'images.')}/images/products/{path}/{min(imgs, key=int)}.400.jpg"


def lookup_images(api: SlevomerApi, codes: dict[str, str], minutes: float) -> int:
    """Dohledá fotky v produktovém API (OFF dovoluje 100 dotazů/min) a pošle je serveru."""
    t0 = time.time()
    found: list[dict] = []
    done = updated = 0
    for code, src in codes.items():
        if time.time() - t0 > minutes * 60:
            print(f"  časový limit dohledávání fotek: {done}/{len(codes)}", flush=True)
            break
        host = PRODUCT_API.get(src, PRODUCT_API["off"])
        try:
            res = _get_json(f"https://{host}/api/v2/product/{code}?fields=code,image_front_url,images", tries=2)
            url = image_from_product(res.get("product") or {}, host) if res.get("status") == 1 else None
        except RuntimeError:
            url = None
        if url:
            found.append({"code": code, "url": url})
        done += 1
        if len(found) >= 200:
            updated += api.post("/v1/ingest/product-images", {"items": found}).get("updated", 0)
            found.clear()
        time.sleep(0.65)
    if found:
        updated += api.post("/v1/ingest/product-images", {"items": found}).get("updated", 0)
    return updated


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Import produktů z Open Food Facts a sesterských databází do Slevoměru")
    ap.add_argument("--limit", type=int, help="jen prvních N produktů z každého zdroje (test)")
    ap.add_argument("--only", choices=["off", *SISTERS], help="jen jeden zdroj")
    ap.add_argument("--image-minutes", type=float, default=150, help="časový limit dohledávání fotek")
    args = ap.parse_args(argv)

    api = SlevomerApi(timeout=120)
    run = api.post("/v1/ingest/run/start", {"source": "off_products", "run_ref": os.environ.get("GITHUB_RUN_ID", "manual")})
    run_id = run["run_id"]
    stats = {"sent": 0, "saved": 0, "skipped": 0, "need_image": 0, "images_found": 0}
    buf: list[dict] = []
    need: dict[str, str] = {}

    def flush():
        if not buf:
            return
        res = api.post("/v1/ingest/products", {"run_id": run_id, "items": buf})
        stats["sent"] += len(buf)
        stats["saved"] += res["saved"]
        stats["skipped"] += res["skipped"]
        src = {str(p.get("code")): p.get("source", "off") for p in buf}
        for code in res.get("need_image") or []:
            need[code] = src.get(code) or src.get(code.lstrip("0")) or "off"
        buf.clear()

    try:
        sources = [args.only] if args.only else ["off", *SISTERS]
        for src in sources:
            gen = fetch_off(args.limit) if src == "off" else fetch_sister(src, args.limit)
            for p in gen:
                buf.append(p)
                if len(buf) >= BATCH:
                    flush()
            flush()
        stats["need_image"] = len(need)
        print(f"Dohledávám fotky k {len(need)} produktům…", flush=True)
        stats["images_found"] = lookup_images(api, need, args.image_minutes)
        api.post("/v1/ingest/run/finish", {"run_id": run_id, "status": "ok", "stats": stats})
    except Exception as e:  # noqa: BLE001
        api.post("/v1/ingest/run/finish", {"run_id": run_id, "status": "failed", "stats": stats, "message": str(e)[:1000]})
        raise
    print("Hotovo:", stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
