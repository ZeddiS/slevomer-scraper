"""Úprava fotek produktů: server → seznam práce → stáhnout → upravit (AI / bílý čtverec) → nahrát WebP.

    python -m slevomer_scraper.images                         # dokud je práce (max. --minutes)
    python -m slevomer_scraper.images --shard 1 --shards 8    # souběžné běhy (matice v GitHub Actions)
    python -m slevomer_scraper.images --limit 20 --dry-run    # test bez nahrání, výsledky do ./images-out
"""
from __future__ import annotations

import argparse
import base64
import io
import os
import sys
import time
import urllib.request

from PIL import Image

from ..api import SlevomerApi
from . import process as P

UA = "SlevomerScraper/0.3 (+https://slevy.zeddis.xyz)"
MAX_BYTES = 15 * 1024 * 1024


def download(url: str) -> bytes:
    if url.startswith("https://binbox.rossmann.cz/") and "size=" not in url:
        url += ("&" if "?" in url else "?") + "size=960px"   # Rossmann dává originál v PNG 2400 px (~7 MB)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("fotka je příliš velká")
    return data


def handle(item: dict, seg: P.Segmenter | None, pages: dict) -> dict:
    if item["kind"] == "leaflet":
        if seg is None:
            raise ValueError("výřez z letáku potřebuje AI")
        if item["page_url"] not in pages:
            if len(pages) > 20:
                pages.clear()
            pages[item["page_url"]] = Image.open(io.BytesIO(download(item["page_url"]))).convert("RGB")
        tile = P.leaflet_tile(pages[item["page_url"]], item["bbox"])
        res = P.cutout(P.clean_tile(tile), seg, tile=True)
    else:
        res = P.process(download(item["url"]), item.get("mode", "ai"), seg)
    return {
        "product_id": item["product_id"], "ok": True, "source": item.get("source"), "offer_id": item.get("offer_id"),
        "main_b64": base64.b64encode(res.main).decode(), "thumb_b64": base64.b64encode(res.thumb).decode(),
        "mode": res.mode, "quality": res.quality, "notes": res.notes,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Úprava fotek produktů Slevoměru")
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--shards", type=int, default=1)
    ap.add_argument("--minutes", type=float, default=50)
    ap.add_argument("--limit", type=int, default=0, help="max. počet fotek (test)")
    ap.add_argument("--model", default=os.environ.get("SLV_SEG_MODEL", "birefnet"))
    ap.add_argument("--dry-run", action="store_true", help="nenahrávat, uložit do ./images-out")
    args = ap.parse_args(argv)

    api = SlevomerApi(timeout=120)
    seg = None
    t0 = time.time()
    pages: dict = {}
    stats = {"done": 0, "ai": 0, "square": 0, "failed": 0}
    while time.time() - t0 < args.minutes * 60:
        want = 10 if not args.limit else min(10, args.limit - stats["done"] - stats["failed"])
        if want <= 0:
            break
        batch = api.post("/v1/ingest/images/todo", {"limit": want, "shard": args.shard, "shards": args.shards}).get("items") or []
        if not batch:
            break
        out = []
        for item in batch:
            try:
                if seg is None and (item.get("mode") == "ai" or item["kind"] == "leaflet"):
                    seg = P.Segmenter(args.model, threads=os.cpu_count())
                r = handle(item, seg, pages)
                stats["done"] += 1
                stats[r["mode"]] += 1
                if args.dry_run:
                    os.makedirs("images-out", exist_ok=True)
                    with open(f"images-out/{item['product_id']}-{r['mode']}-q{r['quality']}.webp", "wb") as f:
                        f.write(base64.b64decode(r["main_b64"]))
                out.append(r)
            except Exception as e:  # noqa: BLE001 — jedna rozbitá fotka nesmí zastavit běh
                stats["failed"] += 1
                out.append({"product_id": item["product_id"], "ok": False, "error": f"{type(e).__name__}: {e}"[:150]})
                print(f"  produkt {item['product_id']}: {e}", flush=True)
        if not args.dry_run:
            # Po menších dávkách: tělo s 10 fotkami má ~0,5 MB.
            api.post("/v1/ingest/images", {"items": out})
        print(f"  {stats} ({time.time() - t0:.0f} s)", flush=True)
    print("Hotovo:", stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
