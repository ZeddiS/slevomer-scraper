"""Jednotná úprava fotek produktů.

Každá fotka skončí jako čtverec 600×600 s bílým pozadím, produkt vycentrovaný se stejným
odsazením, uložená jako WebP (+ náhled 300×300). Dva režimy:

* ``ai``     – neuronová síť vyřízne produkt z pozadí (stůl, ruka, regál) a posadí ho na bílou.
               Když si síť není jistá, použije se automaticky režim ``square`` a fotka se označí
               k ruční kontrole v adminu.
* ``square`` – jen ořízne prázdné okraje a vycentruje fotku na bílý čtverec (pozadí zůstane).

Model běží přes onnxruntime (bez PyTorch), soubory modelů se stahují z vydání projektu rembg
(MIT/Apache 2.0) a cachují se v GitHub Actions.
"""
from __future__ import annotations

import io
import os
import urllib.request
from dataclasses import dataclass, field

import numpy as np
from PIL import Image, ImageFilter, ImageOps

SIZE = 600
THUMB = 300
PAD_AI = 0.08        # odsazení vyříznutého produktu od okraje čtverce
PAD_SQUARE = 0.04
WEBP_Q = 82
THUMB_Q = 78

MODELS = {
    # název: (soubor, vstupní velikost, mean, std, sigmoid výstupu)
    "isnet": ("isnet-general-use.onnx", 1024, (0.5, 0.5, 0.5), (1.0, 1.0, 1.0), False),
    "birefnet": ("BiRefNet-general-bb_swin_v1_tiny-epoch_232.onnx", 1024, (0.485, 0.456, 0.406), (0.229, 0.224, 0.225), True),
    "u2net": ("u2net.onnx", 320, (0.485, 0.456, 0.406), (0.229, 0.224, 0.225), False),
}
MODEL_URL = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/"


@dataclass
class Result:
    main: bytes                  # WebP 600×600
    thumb: bytes                 # WebP 300×300
    mode: str                    # skutečně použitý režim (ai / square)
    quality: int                 # 0–100, jak si je úprava jistá (u square 100)
    notes: list[str] = field(default_factory=list)


class Segmenter:
    def __init__(self, name: str = "birefnet", model_dir: str | None = None, threads: int | None = None):
        import onnxruntime as ort

        fname, self.size, mean, std, self.sigmoid = MODELS[name]
        model_dir = model_dir or os.environ.get("SLV_MODEL_DIR") or os.path.join(os.path.expanduser("~"), ".slevomer-models")
        os.makedirs(model_dir, exist_ok=True)
        path = os.path.join(model_dir, fname)
        if not os.path.exists(path) or os.path.getsize(path) < 1_000_000:
            print(f"Stahuji model {fname}…", flush=True)
            urllib.request.urlretrieve(MODEL_URL + fname, path + ".part")
            os.replace(path + ".part", path)
        opts = ort.SessionOptions()
        if threads:
            opts.intra_op_num_threads = threads
        self.session = ort.InferenceSession(path, opts, providers=["CPUExecutionProvider"])
        self.input = self.session.get_inputs()[0].name
        self.mean = np.array(mean, dtype=np.float32).reshape(3, 1, 1)
        self.std = np.array(std, dtype=np.float32).reshape(3, 1, 1)
        self.name = name

    def mask(self, img: Image.Image) -> np.ndarray:
        """Maska popředí 0..1 ve velikosti obrázku."""
        x = np.asarray(img.convert("RGB").resize((self.size, self.size), Image.BICUBIC), dtype=np.float32)
        x = x / max(float(x.max()), 1e-6)
        x = (x.transpose(2, 0, 1) - self.mean) / self.std
        out = self.session.run(None, {self.input: x[None].astype(np.float32)})[0][0, 0]
        if self.sigmoid:
            out = 1.0 / (1.0 + np.exp(-out))
        lo, hi = float(out.min()), float(out.max())
        out = (out - lo) / max(hi - lo, 1e-6)
        m = Image.fromarray((out * 255).astype(np.uint8)).resize(img.size, Image.BICUBIC)
        return np.asarray(m, dtype=np.float32) / 255.0


def load(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, img)
    img = img.convert("RGB")
    # Velké fotky zmenšit předem (rychlost, paměť); 1200 px na delší straně stačí na výsledných 600.
    if max(img.size) > 1200:
        img.thumbnail((1200, 1200), Image.LANCZOS)
    return img


def _components(binary: np.ndarray) -> tuple[np.ndarray, list[int]]:
    """Souvislé oblasti (4-okolí) na zmenšené masce; vrací štítky a velikosti. Bez SciPy."""
    h, w = binary.shape
    labels = np.zeros((h, w), dtype=np.int32)
    sizes: list[int] = [0]
    cur = 0
    for y0 in range(h):
        row = binary[y0]
        for x0 in np.flatnonzero(row & (labels[y0] == 0)):
            if labels[y0, x0]:
                continue
            cur += 1
            stack = [(y0, x0)]
            labels[y0, x0] = cur
            n = 0
            while stack:
                y, x = stack.pop()
                n += 1
                for yy, xx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                    if 0 <= yy < h and 0 <= xx < w and binary[yy, xx] and not labels[yy, xx]:
                        labels[yy, xx] = cur
                        stack.append((yy, xx))
            sizes.append(n)
    return labels, sizes


def _keep_main_objects(alpha: np.ndarray) -> np.ndarray:
    """Zahodí drobné odštěpky masky (šum, kus cenovky) — nechá největší objekt a ty srovnatelné."""
    small = Image.fromarray((alpha * 255).astype(np.uint8))
    small.thumbnail((160, 160), Image.BILINEAR)
    b = np.asarray(small) > 127
    if not b.any():
        return alpha
    labels, sizes = _components(b)
    if len(sizes) <= 2:
        return alpha
    biggest = max(sizes[1:])
    keep = np.zeros(len(sizes), dtype=bool)
    for i, s in enumerate(sizes):
        if i and s >= biggest * 0.15:
            keep[i] = True
    km = Image.fromarray((keep[labels] * 255).astype(np.uint8)).resize(alpha.shape[::-1], Image.NEAREST)
    km = km.filter(ImageFilter.MaxFilter(9))   # neořezat okraje objektu
    return alpha * (np.asarray(km, dtype=np.float32) / 255.0)


def _closeup(img: Image.Image, alpha: np.ndarray) -> bool:
    """Je mimo masku stejně „rušno“ (text, grafika obalu) jako v ní? Pozadí bývá hladké."""
    small = img.convert("L").resize((256, 256), Image.BILINEAR)
    g = np.asarray(small, dtype=np.float32)
    grad = np.zeros_like(g)
    grad[:, 1:] += np.abs(np.diff(g, axis=1))
    grad[1:, :] += np.abs(np.diff(g, axis=0))
    a = np.asarray(Image.fromarray((alpha * 255).astype(np.uint8)).resize((256, 256), Image.BILINEAR), dtype=np.float32) / 255
    inside, outside = a > 0.5, a < 0.1
    if outside.mean() < 0.15 or inside.mean() < 0.02:
        return False
    rgb = np.asarray(img.convert("RGB").resize((256, 256), Image.BILINEAR), dtype=np.float32)
    sat = rgb.max(axis=2) - rgb.min(axis=2)
    ratio = grad[outside].mean() / max(grad[inside].mean(), 1e-3)
    # Vyladěno na vzorku fotek z OFF (2026-11-29): obal zblízka má mimo masku syté barvy a text.
    return ratio > 0.75 or (ratio > 0.4 and sat[outside].mean() > 50)


def _bbox(mask: np.ndarray, thr: float) -> tuple[int, int, int, int] | None:
    ys, xs = np.nonzero(mask > thr)
    if len(xs) == 0:
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def _square(img: Image.Image, pad: float) -> Image.Image:
    w, h = img.size
    inner = int(SIZE * (1 - 2 * pad))
    scale = min(inner / w, inner / h)
    img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
    canvas = Image.new("RGB", (SIZE, SIZE), (255, 255, 255))
    canvas.paste(img, ((SIZE - img.width) // 2, (SIZE - img.height) // 2))
    return canvas


def _encode(canvas: Image.Image) -> tuple[bytes, bytes]:
    a = io.BytesIO()
    canvas.save(a, "WEBP", quality=WEBP_Q, method=6)
    b = io.BytesIO()
    canvas.resize((THUMB, THUMB), Image.LANCZOS).save(b, "WEBP", quality=THUMB_Q, method=6)
    return a.getvalue(), b.getvalue()


def trim_borders(img: Image.Image) -> Image.Image:
    """Ořízne jednolité okraje (bílé pozadí, rámeček skenu) podle barvy rohů."""
    a = np.asarray(img, dtype=np.int16)
    h, w = a.shape[:2]
    corners = np.array([a[0, 0], a[0, w - 1], a[h - 1, 0], a[h - 1, w - 1]])
    bg = np.median(corners, axis=0)
    diff = np.abs(a - bg).max(axis=2)
    box = _bbox(diff.astype(np.float32), 28)
    if box is None:
        return img
    x0, y0, x1, y1 = box
    if (x1 - x0) * (y1 - y0) < 0.2 * w * h:   # ořez by snědl skoro všechno → nechat
        return img
    m = 2
    return img.crop((max(0, x0 - m), max(0, y0 - m), min(w, x1 + m), min(h, y1 + m)))


def square(img: Image.Image, pad: float = PAD_SQUARE) -> Result:
    main, thumb = _encode(_square(trim_borders(img), pad))
    return Result(main, thumb, "square", 100)


def cutout(img: Image.Image, seg: Segmenter, tile: bool = False) -> Result:
    """Vyříznutí produktu. ``tile`` = výřez karty z letáku (víc šumu, hledá se hlavní objekt)."""
    alpha = seg.mask(img)
    alpha = np.clip((alpha - 0.08) / 0.84, 0, 1)
    alpha = _keep_main_objects(alpha)
    notes: list[str] = []
    fg = float((alpha > 0.5).mean())
    unsure = float(((alpha > 0.15) & (alpha < 0.85)).mean()) / max(fg, 1e-3)
    box = _bbox(alpha, 0.5)
    quality = 100
    if box is None or fg < 0.03:
        notes.append("produkt nenalezen")
        quality = 0
    else:
        bw, bh = box[2] - box[0], box[3] - box[1]
        cover = bw * bh / (img.width * img.height)
        if fg > 0.97:
            notes.append("maska přes celou fotku")
            quality -= 60
        if unsure > 0.35:
            notes.append("nejisté okraje")
            quality -= int(min(50, unsure * 80))
        if cover < (0.04 if tile else 0.08):
            notes.append("malý objekt")
            quality -= 40
        if min(bw, bh) < 40:
            notes.append("objekt příliš malý v pixelech")
            quality -= 50
        if not tile and _closeup(img, alpha):
            # Obal vyplňuje celou fotku (kolem „produktu“ je text a grafika, ne pozadí) → síť by
            # vyřízla jen kus obalu. Takovou fotku stačí vycentrovat, vyřezávat není co.
            r = square(img)
            r.notes = ["fotka zblízka, bez vyřezávání"]
            return r
        if not tile:
            k = max(2, int(0.01 * max(alpha.shape)))
            on = alpha > 0.5
            sides = [on[:k].any(0).mean(), on[-k:].any(0).mean(), on[:, :k].any(1).mean(), on[:, -k:].any(1).mean()]
            if sum(1 for x in sides if x > 0.3) >= 2:
                notes.append("produkt možná uříznutý okrajem fotky")
                quality -= 45   # pod 60 = seznam „Nejisté AI“ v adminu, výsledek se ale použije
    quality = max(0, min(100, quality))
    if quality < 40:
        if tile:
            raise ValueError("výřez z letáku se nepodařil: " + ", ".join(notes))
        r = square(img)
        r.quality = quality
        r.notes = notes + ["použit bílý čtverec"]
        return r

    rgb = np.asarray(img, dtype=np.float32)
    a = alpha[..., None]
    comp = rgb * a + 255.0 * (1 - a)
    x0, y0, x1, y1 = box
    m = max(2, int(0.01 * max(img.size)))
    crop = Image.fromarray(comp.clip(0, 255).astype(np.uint8)).crop(
        (max(0, x0 - m), max(0, y0 - m), min(img.width, x1 + m), min(img.height, y1 + m)))
    main, thumb = _encode(_square(crop, PAD_AI))
    return Result(main, thumb, "ai", quality, notes)


def leaflet_tile(page: Image.Image, bbox: list[float]) -> Image.Image:
    """Výřez karty nabídky ze stránky letáku (bbox = x, y, w, h v 0..1)."""
    x, y, w, h = bbox
    W, H = page.size
    box = (int(x * W), int(y * H), int(min(1, x + w) * W), int(min(1, y + h) * H))
    return page.convert("RGB").crop(box)


def clean_background(img: Image.Image) -> bool:
    """Fotka už má jednolité světlé pozadí (studiová fotka z e-shopu) → vyřezávat netřeba, AI by
    u bílého obalu na bílém pozadí spíš kus obalu uřízla."""
    rgb = np.asarray(img.convert("RGB").resize((256, 256), Image.BILINEAR), dtype=np.float32)
    g = rgb.mean(axis=2)
    ring = np.zeros((256, 256), bool)
    ring[:8] = ring[-8:] = True
    ring[:, :8] = ring[:, -8:] = True
    grad = np.zeros_like(g)
    grad[:, 1:] += np.abs(np.diff(g, axis=1))
    grad[1:, :] += np.abs(np.diff(g, axis=0))
    return bool(rgb[ring].std(axis=0).mean() < 14 and grad[ring].mean() < 2.5 and g[ring].mean() > 200)


def process(data: bytes, mode: str, seg: Segmenter | None) -> Result:
    img = load(data)
    if mode == "square" or seg is None:
        return square(img)
    if clean_background(img):
        r = square(img, PAD_AI)   # stejné odsazení jako u vyříznutých fotek
        r.notes = ["fotka už má čisté pozadí"]
        return r
    return cutout(img, seg)


def clean_tile(tile: Image.Image) -> Image.Image:
    """Karta z letáku bez textů a cenovek (OCR je najde a zabělí), ať AI vyřízne fotku produktu, ne cenovku."""
    import cv2
    from ..checks import engine

    a = np.asarray(tile.convert("RGB")).copy()
    h, w = a.shape[:2]
    res = engine()(a)
    mask = np.zeros((h + 2, w + 2), np.uint8)
    for box in (res.boxes if res is not None and res.boxes is not None else []):
        xs = [int(p[0]) for p in box]
        ys = [int(p[1]) for p in box]
        x0, x1, y0, y1 = max(0, min(xs)), min(w - 1, max(xs)), max(0, min(ys)), min(h - 1, max(ys))
        ring = np.concatenate([a[y0, x0:x1 + 1], a[y1, x0:x1 + 1], a[y0:y1 + 1, x0], a[y0:y1 + 1, x1]])
        bg = np.median(ring, axis=0)
        if bg.max() - bg.min() > 60 or bg.max() < 120:   # sytá nebo tmavá plocha pod textem = cenovka
            cv2.floodFill(a, mask, (x0, y0), (255, 255, 255), (40, 40, 40), (40, 40, 40), cv2.FLOODFILL_FIXED_RANGE | 8)
        a[max(0, y0 - 3):y1 + 3, max(0, x0 - 3):x1 + 3] = 255
    return Image.fromarray(a)
