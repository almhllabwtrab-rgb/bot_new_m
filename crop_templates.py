#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
crop_templates.py - crop UI templates from a screenshot (file or live ADB device).

All coordinates are NORMALIZED (0.0 - 1.0) so the same preset works on any
screen resolution:   CX, CY = centre of the box,  BW, BH = box width / height.

Examples
--------
  # list every preset
  python crop_templates.py --list

  # draw all preset boxes on a screenshot so you can calibrate them visually
  python crop_templates.py --image screen.png --preview

  # crop every preset from a screenshot file
  python crop_templates.py --image screen.png

  # crop only some presets directly from the connected device
  python crop_templates.py --adb --only close_x,search_btn

  # custom crop:  NAME CX CY BW BH
  python crop_templates.py --image screen.png --custom my_button 0.5 0.8 0.2 0.06

Each crop is saved to templates/<name>.png and config.json is updated with
"templates" (name -> path) and "template_ref" (name -> [screen_w, screen_h]) so the
bot can rescale templates when the screen resolution changes.
"""

import argparse
import json
import os
import re
import subprocess
import sys

import cv2
import numpy as np

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

# name: (cx, cy, bw, bh)   -- normalized centre + box size
PRESETS = {
    # ---- popups ----------------------------------------------------------
    "close_x": (0.93, 0.08, 0.10, 0.06),
    "confirm_btn": (0.50, 0.62, 0.30, 0.06),
    # ---- radial building menu -------------------------------------------
    "upgrade_btn": (0.35, 0.42, 0.12, 0.07),
    "details_btn": (0.50, 0.36, 0.12, 0.07),
    "theme_btn": (0.65, 0.42, 0.12, 0.07),
    "collect_btn": (0.30, 0.52, 0.12, 0.07),
    "speedup_btn": (0.70, 0.52, 0.12, 0.07),
    "recruit_btn": (0.36, 0.62, 0.12, 0.07),
    "speedup_gold_btn": (0.64, 0.62, 0.12, 0.07),
    "speedup_props_btn": (0.50, 0.66, 0.12, 0.07),
    "wish_btn": (0.50, 0.30, 0.12, 0.07),
    # ---- quests screen tabs ---------------------------------------------
    "suggested_quests_tab": (0.20, 0.14, 0.28, 0.05),
    "daily_quests_tab": (0.50, 0.14, 0.28, 0.05),
    "power_upgrade_tab": (0.80, 0.14, 0.28, 0.05),
    # ---- map search & attack controls -----------------------------------
    "rebels_tab": (0.10, 0.70, 0.14, 0.05),
    "training_camps_tab": (0.26, 0.70, 0.14, 0.05),
    "farms_tab": (0.42, 0.70, 0.14, 0.05),
    "sawmills_tab": (0.58, 0.70, 0.14, 0.05),
    "mines_tab": (0.74, 0.70, 0.14, 0.05),
    "raiders_tab": (0.90, 0.70, 0.14, 0.05),
    "level_plus_btn": (0.85, 0.78, 0.08, 0.05),
    "search_btn": (0.50, 0.86, 0.30, 0.06),
    "auto_attack_btn": (0.30, 0.88, 0.22, 0.06),
    "attack_x4_btn": (0.55, 0.88, 0.20, 0.06),
    "attack_btn": (0.80, 0.88, 0.20, 0.06),
    # ---- navigation helpers used by the quest / map flows ---------------
    "map_btn": (0.92, 0.93, 0.12, 0.06),
    "city_btn": (0.92, 0.93, 0.12, 0.06),
    "quests_btn": (0.08, 0.80, 0.10, 0.06),
    # ---- quest actions ---------------------------------------------------
    "claim_btn": (0.82, 0.30, 0.16, 0.05),
    "donate_btn": (0.50, 0.75, 0.25, 0.06),
    "craft_btn": (0.50, 0.75, 0.25, 0.06),
    "heal_btn": (0.50, 0.75, 0.25, 0.06),
    "summon_btn": (0.50, 0.80, 0.30, 0.06),
    "checkin_btn": (0.50, 0.70, 0.30, 0.06),
    "deal_btn": (0.50, 0.70, 0.30, 0.06),
    # ---- wishes ----------------------------------------------------------
    "wish_free_btn": (0.50, 0.78, 0.30, 0.06),
    "wish_type_wheat": (0.20, 0.50, 0.16, 0.08),
    "wish_type_wood": (0.40, 0.50, 0.16, 0.08),
    "wish_type_iron": (0.60, 0.50, 0.16, 0.08),
    "wish_type_grain": (0.80, 0.50, 0.16, 0.08),
    # ---- quest rows (crop the row label of each daily quest) -------------
    "quest_confrontations": (0.35, 0.35, 0.45, 0.06),
    "quest_pearl_donation": (0.35, 0.35, 0.45, 0.06),
    "quest_craft_traps": (0.35, 0.35, 0.45, 0.06),
    "quest_alliance_donation": (0.35, 0.35, 0.45, 0.06),
    "quest_heal_wounded": (0.35, 0.35, 0.45, 0.06),
    "quest_advanced_hero_summon": (0.35, 0.35, 0.45, 0.06),
    "quest_check_in": (0.35, 0.35, 0.45, 0.06),
    "quest_alliance_deals": (0.35, 0.35, 0.45, 0.06),
}

NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


# --------------------------------------------------------------------------
# config helpers
# --------------------------------------------------------------------------
def read_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception as exc:  # corrupt file
            print(f"[!] config.json could not be read ({exc}); a fresh one will be used.")
    return {}


def write_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


def register_templates(entries):
    """entries: {name: (rel_path, (w, h))}"""
    cfg = read_config()
    templates = cfg.get("templates")
    refs = cfg.get("template_ref")
    if not isinstance(templates, dict):
        templates = {}
    if not isinstance(refs, dict):
        refs = {}
    for name, (rel, size) in entries.items():
        templates[name] = rel
        refs[name] = [int(size[0]), int(size[1])]
    cfg["templates"] = templates
    cfg["template_ref"] = refs
    write_config(cfg)


# --------------------------------------------------------------------------
# screenshot sources
# --------------------------------------------------------------------------
def screenshot_from_file(path):
    img = cv2.imread(path, cv2.IMREAD_COLOR)
    if img is None:
        raise SystemExit(f"[x] Could not read image: {path}")
    return img


def screenshot_from_adb(adb_path, serial):
    cmd = [adb_path]
    if serial:
        cmd += ["-s", serial]
    cmd += ["exec-out", "screencap", "-p"]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=30)
    except FileNotFoundError:
        raise SystemExit(f"[x] ADB not found at '{adb_path}'. Install platform-tools or pass --adb-path.")
    except subprocess.TimeoutExpired:
        raise SystemExit("[x] ADB timed out while taking the screenshot.")
    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode(errors="ignore").strip()
        raise SystemExit(f"[x] ADB screenshot failed: {err or 'no data returned'}")
    img = cv2.imdecode(np.frombuffer(proc.stdout, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise SystemExit("[x] ADB returned data that is not a valid image.")
    return img


# --------------------------------------------------------------------------
# cropping
# --------------------------------------------------------------------------
def box_pixels(shape, cx, cy, bw, bh):
    h, w = shape[:2]
    x0 = int(round((cx - bw / 2.0) * w))
    y0 = int(round((cy - bh / 2.0) * h))
    x1 = int(round((cx + bw / 2.0) * w))
    y1 = int(round((cy + bh / 2.0) * h))
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(w, x1), min(h, y1)
    return x0, y0, x1, y1


def crop_one(screen, name, cx, cy, bw, bh):
    if not NAME_RE.match(name):
        print(f"[x] {name}: invalid name (use letters, digits, _ and - only)")
        return None
    for label, val in (("CX", cx), ("CY", cy), ("BW", bw), ("BH", bh)):
        if not (0.0 <= val <= 1.0):
            print(f"[x] {name}: {label}={val} is outside 0.0 - 1.0")
            return None
    if bw <= 0 or bh <= 0:
        print(f"[x] {name}: BW and BH must be greater than 0")
        return None
    x0, y0, x1, y1 = box_pixels(screen.shape, cx, cy, bw, bh)
    if (x1 - x0) < 4 or (y1 - y0) < 4:
        print(f"[x] {name}: crop is too small ({x1 - x0}x{y1 - y0}px)")
        return None
    crop = screen[y0:y1, x0:x1]
    os.makedirs(TEMPLATES_DIR, exist_ok=True)
    out = os.path.join(TEMPLATES_DIR, f"{name}.png")
    if not cv2.imwrite(out, crop):
        print(f"[x] {name}: could not write {out}")
        return None
    print(f"[+] {name:<28} {x1 - x0:>4}x{y1 - y0:<4} px  ->  templates/{name}.png")
    return f"templates/{name}.png"


def draw_preview(screen, names):
    img = screen.copy()
    for name in names:
        cx, cy, bw, bh = PRESETS[name]
        x0, y0, x1, y1 = box_pixels(img.shape, cx, cy, bw, bh)
        cv2.rectangle(img, (x0, y0), (x1, y1), (0, 255, 255), 2)
        cv2.putText(img, name, (x0 + 2, max(12, y0 + 14)), cv2.FONT_HERSHEY_SIMPLEX,
                    0.4, (0, 0, 255), 1, cv2.LINE_AA)
    os.makedirs(TEMPLATES_DIR, exist_ok=True)
    out = os.path.join(TEMPLATES_DIR, "_preview.png")
    cv2.imwrite(out, img)
    print(f"[+] preview saved: {out}")


def main():
    ap = argparse.ArgumentParser(description="Crop game UI templates using normalized coordinates.")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--image", help="path to a screenshot file")
    src.add_argument("--adb", action="store_true", help="take a screenshot from the connected device")
    ap.add_argument("--adb-path", default=os.environ.get("ADB_PATH") or read_config().get("adb_path") or "adb")
    ap.add_argument("--serial", default=os.environ.get("DEVICE_SERIAL") or read_config().get("device_serial") or "")
    ap.add_argument("--only", help="comma separated preset names to crop (default: all)")
    ap.add_argument("--custom", nargs=5, action="append", metavar=("NAME", "CX", "CY", "BW", "BH"),
                    help="custom crop with normalized values; can be repeated")
    ap.add_argument("--preview", action="store_true", help="draw preset boxes on the screenshot instead of cropping")
    ap.add_argument("--list", action="store_true", help="list all presets and exit")
    args = ap.parse_args()

    if args.list:
        print(f"{'name':<28} {'cx':>5} {'cy':>5} {'bw':>5} {'bh':>5}")
        for name, (cx, cy, bw, bh) in PRESETS.items():
            print(f"{name:<28} {cx:>5.2f} {cy:>5.2f} {bw:>5.2f} {bh:>5.2f}")
        return 0

    if not args.image and not args.adb:
        ap.error("choose a source: --image FILE or --adb")

    screen = screenshot_from_file(args.image) if args.image else screenshot_from_adb(args.adb_path, args.serial)
    h, w = screen.shape[:2]
    print(f"[i] screenshot size: {w}x{h}")

    if args.only:
        names = [n.strip() for n in args.only.split(",") if n.strip()]
        unknown = [n for n in names if n not in PRESETS]
        if unknown:
            print(f"[!] unknown presets ignored: {', '.join(unknown)}")
        names = [n for n in names if n in PRESETS]
    elif args.custom:
        names = []  # only the custom crops were requested
    else:
        names = list(PRESETS.keys())

    if args.preview:
        draw_preview(screen, names or list(PRESETS.keys()))
        return 0

    entries = {}
    for name in names:
        cx, cy, bw, bh = PRESETS[name]
        rel = crop_one(screen, name, cx, cy, bw, bh)
        if rel:
            entries[name] = (rel, (w, h))

    for item in args.custom or []:
        name = item[0]
        try:
            cx, cy, bw, bh = (float(v) for v in item[1:])
        except ValueError:
            print(f"[x] {name}: CX CY BW BH must be numbers")
            continue
        rel = crop_one(screen, name, cx, cy, bw, bh)
        if rel:
            entries[name] = (rel, (w, h))

    if entries:
        register_templates(entries)
        print(f"[+] config.json updated with {len(entries)} template(s)")
    else:
        print("[!] nothing was cropped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
