#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
generate_fallback_templates.py

Creates a valid, non-empty PNG for every preset in crop_templates.PRESETS that does
not exist yet inside templates/.  This guarantees cv2.imread() never returns None
for a known template name and cv2.matchTemplate() never receives an empty image.

IMPORTANT: these are PLACEHOLDER images (coloured noise + the template name).
They will never match the real game UI.  Replace them with real crops using
crop_templates.py.  Existing files are never overwritten unless --force is used.
"""

import argparse
import os
import sys
import zlib

import cv2
import numpy as np

from crop_templates import PRESETS

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")

REF_W, REF_H = 1080, 1920  # reference screen used to size the placeholders
MIN_SIDE = 32


def _valid_png(path):
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        return False
    img = cv2.imread(path, cv2.IMREAD_COLOR)
    return img is not None and img.shape[0] > 0 and img.shape[1] > 0


def _make_image(name, bw, bh):
    w = max(MIN_SIDE, int(round(bw * REF_W)))
    h = max(MIN_SIDE, int(round(bh * REF_H)))
    rng = np.random.default_rng(zlib.crc32(name.encode("utf-8")))
    img = rng.integers(30, 225, size=(h, w, 3), dtype=np.uint8)
    cv2.rectangle(img, (0, 0), (w - 1, h - 1), (255, 255, 255), 2)
    label = name.replace("_btn", "").replace("_tab", "")[:14]
    scale = max(0.3, min(w / 220.0, h / 40.0, 0.7))
    cv2.putText(img, label, (4, h // 2 + 4), cv2.FONT_HERSHEY_SIMPLEX, scale,
                (0, 0, 0), 3, cv2.LINE_AA)
    cv2.putText(img, label, (4, h // 2 + 4), cv2.FONT_HERSHEY_SIMPLEX, scale,
                (255, 255, 255), 1, cv2.LINE_AA)
    return img


def ensure_templates(templates_dir=None, force=False):
    """Create missing (or invalid) template files. Returns the list of names created."""
    folder = templates_dir or TEMPLATES_DIR
    os.makedirs(folder, exist_ok=True)
    created = []
    for name, (_cx, _cy, bw, bh) in PRESETS.items():
        path = os.path.join(folder, f"{name}.png")
        if not force and _valid_png(path):
            continue
        img = _make_image(name, bw, bh)
        if cv2.imwrite(path, img):
            created.append(name)
        else:
            print(f"[x] could not write {path}")
    return created


def main():
    ap = argparse.ArgumentParser(description="Generate placeholder templates for missing files.")
    ap.add_argument("--force", action="store_true", help="overwrite existing templates too (DANGEROUS)")
    args = ap.parse_args()
    created = ensure_templates(force=args.force)
    if created:
        print(f"[+] generated {len(created)} placeholder template(s) in templates/")
        print("    They are only placeholders - crop real ones with crop_templates.py")
    else:
        print("[i] all templates already exist - nothing to do")
    return 0


if __name__ == "__main__":
    sys.exit(main())
