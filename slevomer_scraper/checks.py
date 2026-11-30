"""Druhá nezávislá čtečka cen z letáků (rozhodnutí 2026-11-29: přesnost zdarma, bez API klíčů).

Čtečka PDF (pdf_extract) bere text z vrstvy PDF a občas splete akční cenu s původní, vezme
slogan jako název nebo si „vymyslí“ slevu. Tady se karta každé akce vyřízne z obrázku stránky
letáku a přečte otevřeným OCR (RapidOCR = modely PaddleOCR přes onnxruntime, běží na GitHub
Actions zdarma). Výsledek se porovná s tím, co přečetlo PDF:

* ok        – akční cena na kartě = cena z PDF (největší cena na kartě), sleva i název sedí
* unsure    – něco nesedí nebo chybí (původní cena, sleva, název) → štítek „zkontroluj v letáku“
* mismatch  – na kartě je jiná cena → ke kontrole v adminu
Když PDF zaměnilo akční a původní cenu a sleva to potvrzuje, cena se opraví (příznak „opraveno“).

    python -m slevomer_scraper.checks                 # zkontrolovat neověřené akce na serveru
    python -m slevomer_scraper.checks --shard 0 --shards 4 --minutes 50
"""
from __future__ import annotations

import argparse
import io
import os
import re
import sys
import time
import unicodedata
import urllib.request
from dataclasses import dataclass

from PIL import Image

from .api import SlevomerApi

UA = "SlevomerScraper/0.3 (+https://slevy.zeddis.xyz)"


@dataclass
class Token:
    text: str
    score: float
    h: float
    cx: float
    cy: float


_ENGINE = None


def engine():
    global _ENGINE
    if _ENGINE is None:
        from rapidocr import RapidOCR
        _ENGINE = RapidOCR()
    return _ENGINE


def read(img: Image.Image) -> list[Token]:
    import numpy as np
    img = img.convert("RGB")
    # Malé karty zvětšit: OCR potřebuje písmo aspoň ~15 px.
    if max(img.size) < 500:
        f = 500 / max(img.size)
        img = img.resize((round(img.width * f), round(img.height * f)), Image.LANCZOS)
    res = engine()(np.asarray(img))
    out: list[Token] = []
    if res is None or res.txts is None:
        return out
    scale = 1.0
    for box, txt, sc in zip(res.boxes, res.txts, res.scores):
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        out.append(Token(str(txt).strip(), float(sc), (max(ys) - min(ys)) * scale, sum(xs) / 4 / img.width, sum(ys) / 4 / img.height))
    return out


def fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower())
    return "".join(c for c in s if not unicodedata.combining(c))


UNIT_HINT = re.compile(r"=|kč\s*/|/\s*(kg|l|ks|100)|cena za|1\s*kg|1\s*l\b|100\s*g|100\s*ml|bez klubu|s klubem|kč/", re.I)


def prices(tokens: list[Token]) -> tuple[list[tuple[float, float]], list[int]]:
    """→ ([(cena, výška písma)], [slevy v %]). Ceny za jednotku a čísla s % se do cen nepočítají."""
    found: list[tuple[float, float]] = []
    discounts: list[int] = []
    for t in tokens:
        if t.score < 0.6:
            continue
        s = t.text.replace(" ", "").replace("O", "0") if re.search(r"\d", t.text) else t.text
        if "%" in s:
            m = re.search(r"(\d{1,2})\s*%", s)
            if m:
                discounts.append(int(m.group(1)))
            continue
        if UNIT_HINT.search(t.text):
            continue
        m = re.fullmatch(r"[^\d]*?(\d{1,4})[,.:](\d{2})(?:kč|,-)?[^\d]*", s, re.I)
        if m:
            found.append((int(m.group(1)) + int(m.group(2)) / 100, t.h))
            continue
        m = re.fullmatch(r"[^\d]*?(\d{1,4})[,.]?-[^\d]*", s)          # „199,-“ / „199.-“
        if m:
            found.append((float(m.group(1)), t.h))
            continue
        # Velká cena s horním indexem haléřů („13⁹⁰“) se přečte jako „1390“.
        m = re.fullmatch(r"(\d{3,5})", s)
        if m and not s.startswith("0") and t.h >= 25:
            v = int(s)
            found.append((v // 100 + (v % 100) / 100, t.h))
    return found, discounts


def near(a: float, b: float) -> bool:
    return abs(a - b) < 0.006


def check(offer: dict, tokens: list[Token]) -> dict:
    """Porovnání akce z PDF s OCR karty. Vrací {status, check_price, flags, corrected?}."""
    price = float(offer["price"])
    orig = float(offer["original_price"]) if offer.get("original_price") else None
    disc = int(offer["discount_pct"]) if offer.get("discount_pct") else None
    flags: list[str] = []
    found, discounts = prices(tokens)
    values = [v for v, _ in found]
    if not found:
        return {"status": "unsure", "check_price": None, "flags": ["ocr_bez_ceny"]}
    main = max(found, key=lambda x: x[1])[0]
    corrected = None
    status = "ok"

    if near(main, price):
        pass
    elif any(near(v, price) for v in values):
        # PDF vzalo jako akční cenu menší číslo z karty — typicky původní (přeškrtnutou) cenu.
        implied = round((1 - main / price) * 100) if price > main else None
        disc_ok = implied is not None and ((disc is not None and abs(implied - disc) <= 2) or any(abs(implied - d) <= 2 for d in discounts))
        if price > main and disc_ok and 0.05 < (price - main) / price < 0.7:
            # Sleva tak, jak ji uvádí leták (obchody zaokrouhlují různě: 59,9 % → „−59 %“).
            shown = next((d for d in discounts if abs(implied - d) <= 2), disc if disc is not None and abs(implied - disc) <= 2 else implied)
            corrected = {"price": main, "original_price": price, "discount_pct": shown}
            flags.append("opraveno")
            price, orig, disc = main, price, implied
        else:
            flags.append("cena_neni_nejvetsi")
            status = "unsure"
    elif orig is not None and near(main, orig):
        # Na kartě je čitelná jen původní cena (akční je stylizovaná a OCR ji nepřečte).
        flags.append("akcni_necitelna")
        status = "unsure"
    else:
        flags.append("jina_cena")
        status = "mismatch"

    if orig is not None and not any(near(v, orig) for v in values):
        flags.append("puvodni_nenalezena")
        status = "unsure" if status == "ok" else status
    if disc is not None:
        if discounts and not any(abs(d - disc) <= 1 for d in discounts):
            flags.append("sleva_jina")
            status = "unsure" if status == "ok" else status
        elif not discounts and orig is None:
            flags.append("sleva_nenalezena")
            status = "unsure" if status == "ok" else status

    text = fold(" ".join(t.text for t in tokens))
    words = [w for w in re.findall(r"[a-z]{3,}", fold(offer.get("name") or "")) if w not in ("akce", "cena", "druhy", "ruzne")]
    if words:
        hit = sum(1 for w in words if w[:5] in text)
        if hit / len(words) < 0.6:
            flags.append("nazev_nenalezen")
            status = "unsure" if status == "ok" else status
    out = {"status": status, "check_price": main, "flags": flags}
    if corrected:
        out["corrected"] = corrected
    return out


def tile(page: Image.Image, bbox: list[float], grow: float = 0.04) -> Image.Image:
    """Karta akce ze stránky (bbox x, y, w, h v 0..1), mírně zvětšená — rámeček z PDF bývá těsný."""
    x, y, w, h = bbox
    W, H = page.size
    x0, y0 = max(0.0, x - grow * w), max(0.0, y - grow * h)
    x1, y1 = min(1.0, x + w * (1 + grow)), min(1.0, y + h * (1 + grow))
    return page.convert("RGB").crop((int(x0 * W), int(y0 * H), int(x1 * W), int(y1 * H)))


def download(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Druhá čtečka cen z letáků (OCR)")
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--shards", type=int, default=1)
    ap.add_argument("--minutes", type=float, default=50, help="časový limit běhu")
    ap.add_argument("--limit", type=int, default=0, help="max. počet akcí (test)")
    args = ap.parse_args(argv)
    api = SlevomerApi(timeout=120)
    t0 = time.time()
    pages: dict[str, Image.Image] = {}
    stats = {"checked": 0, "ok": 0, "unsure": 0, "mismatch": 0, "corrected": 0, "errors": 0}
    while time.time() - t0 < args.minutes * 60:
        batch = api.post("/v1/ingest/checks/todo", {"limit": 40, "shard": args.shard, "shards": args.shards}).get("items") or []
        if not batch:
            break
        results = []
        for o in batch:
            try:
                if o["page_url"] not in pages:
                    if len(pages) > 30:
                        pages.clear()
                    pages[o["page_url"]] = Image.open(io.BytesIO(download(o["page_url"]))).convert("RGB")
                r = check(o, read(tile(pages[o["page_url"]], o["bbox"])))
                stats[r["status"]] += 1
                stats["corrected"] += 1 if r.get("corrected") else 0
                results.append({"offer_id": o["offer_id"], **r})
            except Exception as e:  # noqa: BLE001 — jedna rozbitá stránka nesmí zastavit běh
                stats["errors"] += 1
                results.append({"offer_id": o["offer_id"], "status": "unsure", "check_price": None, "flags": ["chyba_ocr"]})
                print(f"  akce {o.get('offer_id')}: {e}", flush=True)
            stats["checked"] += 1
            if args.limit and stats["checked"] >= args.limit:
                break
        api.post("/v1/ingest/checks", {"items": results})
        print(f"  zkontrolováno {stats['checked']} ({stats})", flush=True)
        if args.limit and stats["checked"] >= args.limit:
            break
    print("Hotovo:", stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
