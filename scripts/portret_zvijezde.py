#!/usr/bin/env python3
"""Portret od zvijezda za stranicu prijave.

Iz portretne fotografije izvodi točke (zvijezde) koje cosmos.js na prijavi
sastavlja u lice. Izlaz je app/static/portret.json; bez te datoteke prijava
prikazuje samo zvjezdano nebo.

    python3 scripts/portret_zvijezde.py <fotografija> [--tocke 2600] [--izlaz app/static/portret.json]

Zvijezde se gomilaju na rubovima (oči, obrve, nos, usta, obris lica, kosa) i
na svijetlim plohama lica. Fotografija sama ne ide na poslužitelj, samo točke.
Najbolje radi: lice sprijeda ili u tri četvrtine, ujednačena pozadina, lice
zauzima veći dio kadra. Koristi fotografiju na koju imate pravo objave.
"""
import argparse
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter, ImageOps

W, H = 300, 375  # radna rezolucija, omjer 4:5


def ucitaj(put: Path, izrez=None, izjednaci: bool = False) -> np.ndarray:
    im = ImageOps.exif_transpose(Image.open(put)).convert("L")
    if izrez:
        im = im.crop(izrez)
    # izreži na 4:5 oko sredine (gornja trećina ima prednost: tu je lice)
    w, h = im.size
    if w / h > W / H:
        nw = int(h * W / H)
        x0 = (w - nw) // 2
        im = im.crop((x0, 0, x0 + nw, h))
    else:
        nh = int(w * H / W)
        y0 = max(0, min(h - nh, int((h - nh) * 0.3)))
        im = im.crop((0, y0, w, y0 + nh))
    im = im.resize((W, H), Image.LANCZOS)
    # ravnomjerno osvijetljeno lice: izjednači histogram da oči, obrve i usta iskoče
    im = ImageOps.equalize(im) if izjednaci else ImageOps.autocontrast(im, cutoff=1)
    return np.asarray(im, dtype=np.float32) / 255.0


def vaznost(lum: np.ndarray, fokus: float = 0.62, rubovi: float = 0.35, gama: float = 2.0) -> np.ndarray:
    img = Image.fromarray((lum * 255).astype(np.uint8)).filter(ImageFilter.UnsharpMask(radius=3, percent=120, threshold=2))
    mekano = np.asarray(img.filter(ImageFilter.GaussianBlur(1.2)), dtype=np.float32) / 255.0
    gx = np.zeros_like(mekano); gy = np.zeros_like(mekano)
    gx[:, 1:-1] = mekano[:, 2:] - mekano[:, :-2]
    gy[1:-1, :] = mekano[2:, :] - mekano[:-2, :]
    rub = np.hypot(gx, gy)
    rub = np.clip(rub / (np.percentile(rub, 99) + 1e-6), 0, 1)

    # svijetla pozadina (studio) → zvijezde iz tamnih ploha, inače iz svijetlih
    okvir = np.concatenate([lum[:8].ravel(), lum[-8:].ravel(), lum[:, :8].ravel(), lum[:, -8:].ravel()])
    ploha = (1 - mekano) if okvir.mean() > 0.55 else mekano
    v = rubovi * rub ** 0.8 + ploha ** gama
    # blago utišaj rubove kadra da portret "izroni" iz neba
    yy, xx = np.mgrid[0:H, 0:W]
    vinjeta = np.clip(1.25 - np.hypot((xx - W / 2) / (W * fokus), (yy - H * 0.45) / (H * fokus)), 0, 1) ** 1.5
    return np.clip(v * vinjeta, 0, None)


def uzorkuj(v: np.ndarray, n: int, sjeme: int = 7) -> list:
    rng = np.random.default_rng(sjeme)
    p = v.ravel() / v.sum()
    idx = rng.choice(v.size, size=n, replace=False, p=p)
    ys, xs = np.divmod(idx, W)
    b = v.ravel()[idx]
    b = np.clip(b / np.percentile(b, 97), 0.15, 1.0)
    jx = rng.uniform(-0.5, 0.5, n); jy = rng.uniform(-0.5, 0.5, n)
    # koordinate: x ∈ [-0.5, 0.5], y ∈ [-0.625, 0.625] (omjer 4:5), tri decimale
    return [[round((x + dx) / W - 0.5, 4), round((y + dy) / W - H / W / 2, 4), round(float(s), 2)]
            for x, y, dx, dy, s in zip(xs, ys, jx, jy, b)]


def raster(v: np.ndarray, stupci: int, prag: float = 0.1, sjeme: int = 7) -> list:
    """Mreža zvijezda (kao rasterski tisak): svaka ćelija jedna zvijezda, sjaj = svjetlina.
    Čuva crte lica puno bolje od nasumičnog uzorkovanja jer se svjetlina ne gubi u gustoći."""
    rng = np.random.default_rng(sjeme)
    redci = int(round(stupci * H / W))
    korak = W / stupci
    img = Image.fromarray(np.clip(v / (np.percentile(v, 99.5) + 1e-6) * 255, 0, 255).astype(np.uint8))
    mala = np.asarray(img.resize((stupci, redci), Image.BOX), dtype=np.float32) / 255.0
    out = []
    for r in range(redci):
        for c in range(stupci):
            b = float(mala[r, c])
            if b < prag:
                continue
            x = (c + 0.5 + rng.uniform(-0.28, 0.28)) * korak
            y = (r + 0.5 + rng.uniform(-0.28, 0.28)) * korak
            out.append([round(x / W - 0.5, 4), round(y / W - H / W / 2, 4), round(min(1.0, b), 2)])
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("fotografija", type=Path, nargs="?")
    ap.add_argument("--spoji", nargs=2, type=Path, metavar=("LIJEVO.json", "DESNO.json"),
                    help="spoji dva gotova portreta u jedan portret.json (dva lica jedno nasuprot drugome)")
    ap.add_argument("--tocke", type=int, default=2600)
    ap.add_argument("--izlaz", type=Path, default=Path(__file__).resolve().parents[1] / "app/static/portret.json")
    ap.add_argument("--izrez", help="x0,y0,x1,y1 u pikselima izvorne fotografije (glava i ramena)")
    ap.add_argument("--fokus", type=float, default=0.62, help="manje = jače utišava rubove kadra")
    ap.add_argument("--rubovi", type=float, default=0.35, help="udio rubova naspram svjetline")
    ap.add_argument("--gama", type=float, default=2.0, help="veće = zvijezde samo na najsvjetlijim plohama")
    ap.add_argument("--izjednaci", action="store_true", help="izjednači histogram (za ravnomjerno osvijetljeno lice)")
    ap.add_argument("--raster", type=int, default=0, help="mreža s N stupaca umjesto nasumičnih točaka (npr. 80)")
    ap.add_argument("--prag", type=float, default=0.1, help="raster: ispod ove svjetline nema zvijezde")
    ap.add_argument("--potpis", default="", help="tekst potpisa autora fotografije (prikazuje se na prijavi)")
    ap.add_argument("--potpis-url", default="", help="poveznica na izvor fotografije")
    ap.add_argument("--zrcali-desno", action="store_true", help="uz --spoji: okreni desno lice vodoravno")
    ap.add_argument("--pregled", type=Path, help="PNG pregled točaka (za provjeru prije objave)")
    a = ap.parse_args()

    if a.spoji:
        # lijevo lice gleda udesno, desno ulijevo: desno se zrcali ako je snimljeno u istom smjeru
        lica = [json.loads(p.read_text()) for p in a.spoji]
        if a.zrcali_desno:
            lica[1]["zrcali"] = True
        a.izlaz.write_text(json.dumps({"v": 1, "lica": lica}, separators=(",", ":")))
        print(f"2 lica ({sum(len(l['tocke']) for l in lica)} točaka) → {a.izlaz}")
        return
    if not a.fotografija:
        ap.error("treba fotografija ili --spoji")

    izrez = tuple(int(v) for v in a.izrez.split(",")) if a.izrez else None
    lum = ucitaj(a.fotografija, izrez, a.izjednaci)
    v = vaznost(lum, a.fokus, a.rubovi, a.gama)
    tocke = raster(v, a.raster, a.prag) if a.raster else uzorkuj(v, a.tocke)
    a.izlaz.write_text(json.dumps({"v": 1, "omjer": H / W, "nacin": "raster" if a.raster else "tocke", "stupci": a.raster or None, "potpis": {"tekst": a.potpis, "url": a.potpis_url} if a.potpis else None, "tocke": tocke}, separators=(",", ":")))
    print(f"{len(tocke)} točaka → {a.izlaz} ({a.izlaz.stat().st_size // 1024} KB)")

    if a.pregled:
        S = 3
        im = Image.new("L", (W * S, H * S), 0)
        px = im.load()
        for x, y, b in tocke:
            cx, cy = int((x + 0.5) * W * S), int((y + H / W / 2) * W * S)
            rr = 1 if b < 0.5 else 2
            for dx in range(-rr, rr + 1):
                for dy in range(-rr, rr + 1):
                    if 0 <= cx + dx < W * S and 0 <= cy + dy < H * S:
                        px[cx + dx, cy + dy] = max(px[cx + dx, cy + dy], int(255 * b))
        im.save(a.pregled)
        print(f"pregled → {a.pregled}")


if __name__ == "__main__":
    main()
