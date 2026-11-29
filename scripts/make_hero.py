# /// script
# requires-python = ">=3.10"
# dependencies = ["pillow", "numpy"]
# ///
"""Turn the generated landscape into the dashboard's dithered hero image.

Ordered (Bayer 4x4) dither on a few levels per channel gives the halftone-pixel look;
the pale sky becomes transparent through the same dither, so it dissolves into the
page background in light and dark mode alike. The output is small (about 800 px wide)
and the page scales it up with `image-rendering: pixelated`, so the dots stay crisp.

    uv run make_hero.py ../assets/gen/bluffs.png ../assets/hero.png
"""
import sys

import numpy as np
from PIL import Image, ImageEnhance

src, dst = sys.argv[1], sys.argv[2]
WIDTH, LEVELS = 800, 5

img = Image.open(src).convert("RGB")
img = ImageEnhance.Color(img).enhance(1.25)          # dithering mutes colour; push it back
img = ImageEnhance.Contrast(img).enhance(1.08)
h = round(img.height * WIDTH / img.width)
img = img.resize((WIDTH, h), Image.LANCZOS)
a = np.asarray(img).astype(np.float32) / 255.0

bayer = np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]],
                 dtype=np.float32) / 16.0 + 1 / 32
t = np.tile(bayer, (h // 4 + 1, WIDTH // 4 + 1))[:h, :WIDTH]

# Colour: quantise each channel to LEVELS steps, nudged by the Bayer threshold.
q = np.floor(a * (LEVELS - 1) + t[..., None]) / (LEVELS - 1)
rgb = (np.clip(q, 0, 1) * 255).astype(np.uint8)

# Alpha: how far a pixel is from the pale sky, dithered to on/off dots.
paleness = a.min(axis=2)                              # sky is bright in every channel
spread = a.max(axis=2) - a.min(axis=2)                # and low in saturation
ink = np.clip((1.0 - paleness) * 3.2 + spread * 2.0 - 0.24, 0, 1)
alpha = ((ink > t) * 255).astype(np.uint8)

Image.fromarray(np.dstack([rgb, alpha]), "RGBA").save(dst, optimize=True)
print(f"wrote {dst} ({WIDTH}x{h})")
