"""Archivní ceny ze snímků oficiálních stránek produktů lidl.cz v archive.org (část 3, 2026-11-30).

Proč stránky a ne letáky: archivované PDF letáky Lidlu (2024–2026) jsou jen obrázky bez textu (ověřeno na
vzorku), kdežto snímek stránky produktu nese strukturovaná data obchodu — cenu, případnou původní cenu,
název a EAN — k datu snímku. Agregátory letáků nikdy (CLAUDE.md), tohle je kopie webu samotného obchodu.

Postup: seznam snímků z CDX API → nejvýš jeden snímek na produkt a měsíc → napřed produkty, které server
umí spárovat (známe je z našich akcí), pak ostatní → stáhnout snímek (pomalu, archive.org je sdílený) →
poslat na /v1/ingest/archive. Zpracované snímky si pamatuje server, další běh naváže.

Spuštění:  python -m slevomer_scraper.archive_prices [--minutes 50] [--limit N] [--dry-run]
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
import time
import urllib.error
import urllib.request

from .api import SlevomerApi
from .leaflets.net import UA
from .leaflets.sources import _nuxt, _walk

CDX = "https://web.archive.org/cdx/search/cdx"
DELAY = 1.5
SOURCES = {"lidl": {"prefix": "www.lidl.cz/p/", "ref": re.compile(r"/p(\d{3,12})(?:[/?#]|$)")}}


def _get(url: str, timeout: float = 90, attempts: int = 4) -> bytes:
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
            return gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            last = e
            # 429 = archive.org žádá zpomalit → počkat déle, ne obcházet
            time.sleep(60 if e.code == 429 else 10 * (i + 1))
        except (urllib.error.URLError, TimeoutError, OSError, EOFError) as e:
            last = e
            time.sleep(10 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


def captures(prefix: str, ref_re: re.Pattern) -> list[tuple[str, str, str]]:
    """[(ref, timestamp, původní URL)] — nejvýš jeden snímek na produkt a měsíc."""
    out: dict[tuple[str, str], tuple[str, str, str]] = {}
    resume = None
    while True:
        q = (f"{CDX}?url={prefix}&matchType=prefix&output=json&fl=timestamp,original&filter=statuscode:200"
             f"&filter=mimetype:text/html&collapse=timestamp:6&limit=10000&showResumeKey=true")
        if resume:
            q += "&resumeKey=" + urllib.request.quote(resume, safe="")
        rows = json.loads(_get(q, timeout=180))
        resume = None
        if rows and rows[-1] and len(rows) >= 2 and rows[-2] == []:
            resume = rows[-1][0]
            rows = rows[:-2]
        for r in rows[1:]:
            if len(r) < 2:
                continue
            ts, url = r[0], r[1]
            m = ref_re.search(url)
            if not m:
                continue
            out.setdefault((m.group(1), ts[:6]), (m.group(1), ts, url))
        if not resume:
            break
        time.sleep(DELAY)
    return list(out.values())


def parse_lidl(html: str) -> dict | None:
    """Cena z dat stránky (Nuxt) — záloha JSON-LD."""
    try:
        data = _nuxt(html)
    except (ValueError, RecursionError):
        data = None
    prods = _walk(data, lambda o: isinstance(o, dict) and "productId" in o and isinstance(o.get("price"), dict), []) if data else []
    if prods:
        g = prods[0]
        p = g.get("price") or {}
        price = p.get("price")
        disc = p.get("discount") or {}
        old = disc.get("deletedPrice") or p.get("oldPrice") or None
        lp = (g.get("lidlPlus") or [{}])[0].get("price") if g.get("lidlPlus") else None
        if price is None and lp:
            price = lp.get("price")
        kf = g.get("keyfacts") or {}
        name = (kf.get("fullTitle") or g.get("fullTitle") or kf.get("title") or "").strip()
        if price and name:
            return {"name": name, "price": price, "old_price": old if old and old > price else None,
                    "discounted": bool(old and old > price) or bool(disc.get("showDiscount")),
                    "eans": [str(e) for e in (g.get("eans") or []) if str(e).isdigit()][:5]}
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.S):
        try:
            ld = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(ld, dict) and ld.get("@type") == "Product":
            offers = ld.get("offers") or []
            offers = offers if isinstance(offers, list) else [offers]
            price = next((o.get("price") for o in offers if isinstance(o, dict) and o.get("priceCurrency") == "CZK"), None)
            if price and ld.get("name"):
                return {"name": str(ld["name"]).strip(), "price": price, "old_price": None, "discounted": False, "eans": []}
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="lidl", choices=sorted(SOURCES))
    ap.add_argument("--minutes", type=int, default=50)
    ap.add_argument("--limit", type=int, default=5000)
    ap.add_argument("--unknown-share", type=float, default=0.3, help="podíl snímků produktů, které zatím neumíme spárovat")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    src = SOURCES[a.source]
    t0 = time.time()
    api = None if a.dry_run else SlevomerApi()
    known = {"ids": [], "done": []} if api is None else api.post("/v1/ingest/archive/known", {"source": a.source})
    ids, done = set(known.get("ids") or []), set(known.get("done") or [])
    caps = captures(src["prefix"], src["ref"])
    todo = [c for c in caps if f"{c[0]}|{c[1][:8]}" not in done]
    first = sorted([c for c in todo if c[0] in ids], key=lambda c: c[1], reverse=True)
    rest = sorted([c for c in todo if c[0] not in ids], key=lambda c: c[1], reverse=True)
    n_rest = int(a.limit * a.unknown_share) if first else a.limit
    queue = (first + rest[:n_rest])[: a.limit]
    print(f"{a.source}: {len(caps)} snímků (produkt × měsíc), hotovo {len(caps) - len(todo)}, "
          f"ke stažení {len(todo)} (známé produkty {len(first)}), tento běh max. {len(queue)}")
    batch: list[dict] = []
    stats = {"saved": 0, "unknown": 0, "skipped": 0, "fetched": 0, "errors": 0}

    def flush():
        nonlocal batch
        if batch and api is not None:
            r = api.post("/v1/ingest/archive", {"source": a.source, "items": batch})
            for k in ("saved", "unknown", "skipped"):
                stats[k] += int(r.get(k) or 0)
        batch = []

    for ref, ts, url in queue:
        if time.time() - t0 > a.minutes * 60:
            print("časový limit — pokračuje další běh")
            break
        try:
            html = _get(f"https://web.archive.org/web/{ts}id_/{url}").decode("utf-8", errors="replace")
            stats["fetched"] += 1
        except Exception as e:  # noqa: BLE001 — jeden snímek nesmí shodit běh
            stats["errors"] += 1
            print(f"  chyba {ref} {ts}: {e}", file=sys.stderr)
            if stats["errors"] > 40 and stats["errors"] > stats["fetched"]:
                print("archive.org nejspíš nedostupný — končím", file=sys.stderr)
                break
            time.sleep(DELAY)
            continue
        p = parse_lidl(html)
        item = {"ref": ref, "ts": ts}
        if p:
            item.update(p)
        else:
            item["price"] = 0   # nečitelný snímek → server ho označí, aby se nestahoval znovu
        if a.dry_run:
            print(ref, ts, p)
        batch.append(item)
        if len(batch) >= 40:
            flush()
        time.sleep(DELAY)
    flush()
    print(f"  staženo {stats['fetched']}, uloženo {stats['saved']}, nespárováno {stats['unknown']}, "
          f"nečitelné {stats['skipped']}, chyby {stats['errors']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
