"""Průměrné spotřebitelské ceny z ČSÚ (DataStat, otevřená data) — srovnávací čára „průměr ČR“.

Dvě datové sady (ověřeno 2026-11-30):
- CEN0101D „Průměrné spotřebitelské ceny vybraných druhů zboží – do 2025“ (měsíčně od 2009, terénní šetření)
- CEN0101N „… – od 2026“ (pokladní data obchodů → úroveň se může skokem změnit, server to v grafu vyznačí)
Kódy druhů zboží se mezi sadami liší, spojují se podle názvu. Licence: otevřená data ČSÚ, uvádí se zdroj.

Spuštění:  python -m slevomer_scraper.csu [--dry-run]
"""
from __future__ import annotations

import argparse
import re
import sys
import unicodedata

from .api import SlevomerApi
from .leaflets import net

API = "https://data.csu.gov.cz/api/dotaz/v1/data/sady/"
DATASETS = [("CEN0101D", "survey"), ("CEN0101N", "scanner")]
MONTHS = {"leden": 1, "únor": 2, "březen": 3, "duben": 4, "květen": 5, "červen": 6, "červenec": 7,
          "srpen": 8, "září": 9, "říjen": 10, "listopad": 11, "prosinec": 12}


def fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def parse_name(label: str) -> dict | None:
    """„Máslo [1 kg]“ → {slug, name, unit_qty, unit_kind, unit_text}. Jednotka: kg, l, ks (vždy přepočet na základ)."""
    m = re.match(r"^(.*?)\s*\[([^\]]+)\]\s*$", label.strip())
    if not m:
        return None
    name = re.sub(r"\s*-\s*od \d{4}$", "", m.group(1)).strip()
    name = name[0].upper() + name[1:]
    unit = m.group(2).replace(" ", "").replace(",", ".").lower()
    u = re.match(r"^([\d.]+)(kg|g|l|ml|ks)$", unit)
    if not u:
        return None
    qty, kind = float(u.group(1)), u.group(2)
    if kind == "g":
        qty, kind = qty / 1000, "kg"
    elif kind == "ml":
        qty, kind = qty / 1000, "l"
    slug = re.sub(r"[^a-z0-9]+", "-", fold(name)).strip("-")
    text = m.group(2).strip().replace("1kg", "1 kg")
    return {"slug": slug, "name": name, "unit_qty": round(qty, 4), "unit_kind": kind, "unit_text": text}


def load(dataset: str) -> tuple[dict, dict]:
    """JSON-stat 2.0 → ({slug: info}, {slug: {YYYY-MM: cena}})."""
    d = net.get_json(API + dataset, timeout=120)
    ids, size = d["id"], d["size"]
    tdim = next(i for i in ids if i.upper().startswith("CAS"))
    gdim = next(i for i in ids if i.startswith("CENREP"))
    cat = lambda k: d["dimension"][k]["category"]  # noqa: E731
    tidx = sorted(cat(tdim)["index"].items(), key=lambda x: x[1])
    gidx = sorted(cat(gdim)["index"].items(), key=lambda x: x[1])
    months = []
    for code, _ in tidx:
        lab = cat(tdim)["label"][code]
        mm = re.match(r"^(\S+)\s+(\d{4})$", lab.strip().lower())
        months.append(f"{mm.group(2)}-{MONTHS[mm.group(1)]:02d}" if mm and mm.group(1) in MONTHS else code[:7])
    values = d["value"]
    # Index v ploché řadě podle pořadí dimenzí (row-major)
    strides = {}
    acc = 1
    for i in reversed(range(len(ids))):
        strides[ids[i]] = acc
        acc *= size[i]
    info: dict = {}
    series: dict = {}
    for gcode, gi in gidx:
        p = parse_name(cat(gdim)["label"][gcode])
        if not p:
            print(f"  neznámá jednotka: {cat(gdim)['label'][gcode]}", file=sys.stderr)
            continue
        info[p["slug"]] = p
        s = series.setdefault(p["slug"], {})
        for ti, month in enumerate(months):
            pos = gi * strides[gdim] + ti * strides[tdim]
            v = values.get(str(pos)) if isinstance(values, dict) else (values[pos] if pos < len(values) else None)
            if v is not None:
                s[month] = round(float(v), 2)
    return info, series


def collect() -> list[dict]:
    items: dict = {}
    for ds, method in DATASETS:
        info, series = load(ds)
        for slug, p in info.items():
            it = items.setdefault(slug, {**p, "prices": {}})
            it.update({k: p[k] for k in ("name", "unit_qty", "unit_kind", "unit_text")})  # novější sada má přednost
            for month, v in series.get(slug, {}).items():
                it["prices"][month] = [v, method]
        print(f"{ds}: {len(info)} druhů")
    out = []
    for it in items.values():
        it["prices"] = [[m, v, meth] for m, (v, meth) in sorted(it["prices"].items())]
        if it["prices"]:
            out.append(it)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    items = collect()
    print(f"celkem {len(items)} druhů, {sum(len(i['prices']) for i in items)} měsíčních cen")
    if a.dry_run:
        for it in items[:5]:
            print(it["slug"], it["unit_text"], it["prices"][:2], it["prices"][-2:])
        return 0
    api = SlevomerApi()
    for i in range(0, len(items), 20):
        r = api.post("/v1/ingest/csu", {"items": items[i:i + 20]})
        print(f"  dávka {i // 20 + 1}: {r.get('saved')} cen")
    return 0


if __name__ == "__main__":
    sys.exit(main())
