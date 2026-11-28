"""Значки застосунку «Рейс» із мальованих картинок (PNG на білому фоні) → один спільний аркуш reys/img/icons.webp.

Запуск:  python3 -I tools/icons.py <тека з PNG> [<тека модуля reys>]
Назва файла = назва значка (miss.png → miss). Скрипт прибирає білий фон, вирівнює значок у клітинці,
складає аркуш і вписує перелік назв у app.html (рядок «const ICONS = [...]»). Великі значки (HERO) кладе ще й
окремими файлами ic-<назва>.webp. Потрібні Pillow, numpy, scipy — тільки для цього скрипта, боту вони не потрібні."""
import json
import os
import re
import sys

import numpy as np
from PIL import Image
from scipy import ndimage as ndi

CELL, COLS, PAD = 96, 8, 4
HERO = ("flag", "moon", "lock", "learn", "cup")          # показуються великими — окремий файл 256 px
MIRROR = ("truck",)                               # на смужці маршруту набір сам розвертає значок праворуч (як у звичайної 🚚, що дивиться ліворуч)


def cut(path, white=246):
    """Зовнішня біла область (від країв) стає прозорою, сіра тінь під предметом — напівпрозорою."""
    im = np.asarray(Image.open(path).convert("RGB")).astype(np.int16)
    mn, mx = im.min(axis=2), im.max(axis=2)
    neutral = (mx - mn) <= 10
    lab, _ = ndi.label(neutral & (mn >= white))
    edge = set(np.unique(np.concatenate([lab[0], lab[-1], lab[:, 0], lab[:, -1]]))) - {0}
    outside = np.isin(lab, list(edge))
    ys = np.where((~outside).any(axis=1))[0]
    low = np.zeros_like(outside)
    low[int(ys[0] + 0.84 * (ys[-1] - ys[0])):] = True
    lab2, _ = ndi.label(outside | (neutral & (mn >= 120) & low))
    outside = np.isin(lab2, list(set(np.unique(lab2[outside])) - {0}))
    light = im.mean(axis=2)
    alpha = np.where(outside, np.clip((255 - light) * 1.6, 0, 255), 255)
    near = ndi.binary_dilation(outside) & ~outside
    alpha[near] = np.minimum(alpha[near], np.clip((255 - light[near]) * 3 + 90, 0, 255))
    rgb = im.copy()
    rgb[outside] = 0
    out = Image.fromarray(np.dstack([rgb, alpha]).astype(np.uint8), "RGBA")
    return out.crop(Image.fromarray(alpha.astype(np.uint8)).point(lambda v: 255 if v > 6 else 0).getbbox())


def fit(im, size, pad):
    im = im.copy()
    im.thumbnail((size - 2 * pad, size - 2 * pad), Image.LANCZOS)
    cell = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    cell.alpha_composite(im, ((size - im.width) // 2, (size - im.height) // 2))
    return cell


def main(src, mod):
    names = sorted(f[:-4] for f in os.listdir(src) if re.fullmatch(r"[a-z0-9-]{1,30}\.png", f))
    if not names:
        sys.exit("У теці немає PNG з назвами латинкою")
    rows = -(-len(names) // COLS)
    sheet = Image.new("RGBA", (COLS * CELL, rows * CELL), (0, 0, 0, 0))
    for n, name in enumerate(names):
        im = cut(os.path.join(src, name + ".png"))
        if name in MIRROR:
            im = im.transpose(Image.FLIP_LEFT_RIGHT)
        sheet.alpha_composite(fit(im, CELL, PAD), ((n % COLS) * CELL, (n // COLS) * CELL))
        if name in HERO:
            fit(im, 256, 8).save(os.path.join(mod, "img", f"ic-{name}.webp"), "WEBP", quality=86, method=6)
    sheet.save(os.path.join(mod, "img", "icons.webp"), "WEBP", quality=84, method=6)
    page = os.path.join(mod, "app.html")
    text = open(page, encoding="utf-8").read()
    line = f"const ICONS = {json.dumps(names)}, ICOLS = {COLS}, IHERO = {json.dumps([h for h in HERO if h in names])};"
    text, k = re.subn(r"const ICONS = \[.*?\], ICOLS = \d+, IHERO = \[.*?\];", lambda m: line, text)
    if k != 1:
        sys.exit("У app.html не знайдено рядка «const ICONS = [...]»")
    open(page, "w", encoding="utf-8").write(text)
    print(f"{len(names)} значків, аркуш {sheet.width}×{sheet.height}, {os.path.getsize(os.path.join(mod, 'img', 'icons.webp')) // 1024} КБ")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "reys"))
