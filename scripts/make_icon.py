"""Generate the Desk GPT icon (PNG + multi-size ICO) with Pillow."""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
ASSETS.mkdir(exist_ok=True)
SIZE = 512


def lerp(a: float, b: float, t: float) -> int:
    return int(round(a + (b - a) * t))


def gradient() -> Image.Image:
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    px = img.load()
    c1 = (134, 118, 255)
    c2 = (47, 211, 193)
    for y in range(SIZE):
        for x in range(SIZE):
            t = (x + y) / (2 * (SIZE - 1))
            px[x, y] = (lerp(c1[0], c2[0], t), lerp(c1[1], c2[1], t), lerp(c1[2], c2[2], t), 255)
    return img


def star(cx: float, cy: float, outer: float, inner: float, points: int = 4, rotation: float = -math.pi / 2):
    pts = []
    for i in range(points * 2):
        r = outer if i % 2 == 0 else inner
        angle = rotation + i * math.pi / points
        pts.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    return pts


def rounded_mask(radius: int, inset: int = 0) -> Image.Image:
    mask = Image.new("L", (SIZE, SIZE), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle((inset, inset, SIZE - 1 - inset, SIZE - 1 - inset), radius=radius, fill=255)
    return mask


def main() -> None:
    base = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    grad = gradient()
    outer_mask = rounded_mask(112)
    base.paste(grad, (0, 0), outer_mask)

    # Subtle inner dark panel for depth and contrast.
    overlay = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    od.rounded_rectangle((34, 34, SIZE - 35, SIZE - 35), radius=86, fill=(10, 13, 22, 42), outline=(255, 255, 255, 40), width=4)
    base = Image.alpha_composite(base, overlay)

    draw = ImageDraw.Draw(base)
    # Big white sparkle and small companion sparkle.
    draw.polygon(star(246, 246, 152, 46), fill=(255, 255, 255, 255))
    draw.polygon(star(370, 368, 66, 20), fill=(255, 255, 255, 238))
    # Small accent dot.
    draw.ellipse((128, 366, 164, 402), fill=(255, 255, 255, 170))

    icon_png = base.resize((512, 512), Image.LANCZOS)
    icon_png.save(ASSETS / "icon.png")
    base.resize((256, 256), Image.LANCZOS).save(ASSETS / "icon-256.png")
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    base.save(ASSETS / "icon.ico", format="ICO", sizes=sizes)
    print("icons written:", ASSETS)


if __name__ == "__main__":
    main()
