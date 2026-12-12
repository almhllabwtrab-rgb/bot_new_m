#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Conquerors: Golden Age - Telegram + WebApp automation controller (single entry point).

  * Telegram bot (pyTelegramBotAPI) with inline buttons and commands
  * Embedded Flask server: RTL Arabic WebApp + /health endpoint
  * Multi-threaded automation engine using ADB + OpenCV template matching
  * SQLite database (hq_platform.db): castles + activation codes

Run:        python main.py
Self-check: python main.py --check
"""

import html
import io
import json
import hmac
import hashlib
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

import cv2
import numpy as np
import telebot
from telebot import types
from flask import Flask, jsonify, request, Response

from crop_templates import PRESETS, imread_unicode
from generate_fallback_templates import ensure_templates

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DB_PATH = os.environ.get("HQ_DB_PATH") or os.path.join(BASE_DIR, "hq_platform.db")
START_TIME = time.time()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("hq")


# ==========================================================================
# 1. CONFIGURATION  (environment variables first, then config.json)
# ==========================================================================
DEFAULT_CONFIG = {
    "telegram_token": "",
    "notify_chat_id": "",
    "allowed_user_ids": [],
    "admin_ids": [],
    "webapp_url": "",
    "port": 8080,
    "adb_path": "adb",
    "device_serial": "",
    "game_package": "com.igg.android.conquerors",
    # ---- engine tuning ----
    "match_threshold": 0.82,
    "step_delay": 1.2,
    "app_launch_wait": 25,
    "map_rounds": 3,
    "map_level_clicks": 2,
    "map_attack_mode": "auto",          # auto | x4 | single
    "map_wait_seconds": 10,
    "power_per_attack": 150,
    "hell_points_per_attack": 10,
    "collect_resources": False,
    "building_positions": [[0.30, 0.45], [0.70, 0.45], [0.30, 0.60], [0.70, 0.60]],
    "wish_building_pos": [0.50, 0.50],
    "webapp_dev_mode": False,
    # ---- templates (filled by crop_templates.py) ----
    "templates": {},
    "template_ref": {},
    # ---- optional overrides of the built-in quest flows ----
    "quest_flows": {},
}


def _ids(value):
    """'1, 2;3' / [1,2] / 5 / '' -> [1, 2, 3]"""
    if value is None or value == "":
        return []
    if isinstance(value, (int, float)):
        return [int(value)]
    if isinstance(value, str):
        value = re.split(r"[,\s;]+", value.strip())
    out = []
    for item in value:
        try:
            out.append(int(str(item).strip()))
        except ValueError:
            continue
    return out


def _bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def load_config():
    if not os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_CONFIG, f, ensure_ascii=False, indent=2)
            log.info("config.json was created with default values.")
        except OSError as exc:
            log.warning("could not create config.json: %s", exc)
    file_cfg = {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            file_cfg = loaded
    except FileNotFoundError:
        pass
    except Exception as exc:
        log.error("config.json is invalid (%s) - using defaults + environment", exc)

    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg.update(file_cfg)

    env_map = {
        "TELEGRAM_TOKEN": "telegram_token", "NOTIFY_CHAT_ID": "notify_chat_id",
        "ALLOWED_USER_IDS": "allowed_user_ids", "ADMIN_IDS": "admin_ids",
        "WEBAPP_URL": "webapp_url", "PORT": "port", "ADB_PATH": "adb_path",
        "DEVICE_SERIAL": "device_serial", "GAME_PACKAGE": "game_package",
        "WEBAPP_DEV_MODE": "webapp_dev_mode",
    }
    for env_name, key in env_map.items():
        val = os.environ.get(env_name)
        if val is not None and val.strip() != "":
            cfg[key] = val.strip()

    cfg["telegram_token"] = str(cfg.get("telegram_token") or "").strip()
    cfg["allowed_user_ids"] = _ids(cfg.get("allowed_user_ids"))
    cfg["admin_ids"] = _ids(cfg.get("admin_ids"))
    nid = _ids(cfg.get("notify_chat_id"))
    cfg["notify_chat_id"] = nid[0] if nid else None
    try:
        cfg["port"] = int(cfg.get("port") or 8080)
    except ValueError:
        cfg["port"] = 8080
    cfg["webapp_dev_mode"] = _bool(cfg.get("webapp_dev_mode"))
    cfg["webapp_url"] = str(cfg.get("webapp_url") or "").strip().rstrip("/")
    for key in ("templates", "template_ref", "quest_flows"):
        if not isinstance(cfg.get(key), dict):
            cfg[key] = {}
    return cfg


CFG = load_config()
bot = telebot.TeleBot(CFG["telegram_token"] or "0:missing-token", threaded=True, parse_mode=None)


def is_admin(uid):
    return uid in CFG["admin_ids"]


def is_allowed(uid):
    return uid in CFG["admin_ids"] or uid in CFG["allowed_user_ids"]


# ==========================================================================
# 2. DATABASE  (hq_platform.db)
# ==========================================================================
DB_LOCK = threading.RLock()

QUEST_ORDER = ["confrontations", "pearl_donation", "craft_traps", "alliance_donation",
               "heal_wounded", "advanced_hero_summon", "check_in", "alliance_deals",
               "wish_enabled", "claim_rewards"]

QUEST_LABELS = {
    "confrontations": "خوض المواجهات", "pearl_donation": "تبرع لؤلؤ", "craft_traps": "صنع أفخاخ",
    "alliance_donation": "تبرع للحلف", "claim_rewards": "استلام الجوائز",
    "heal_wounded": "معالجة الجنود الجرحى", "advanced_hero_summon": "السحب المتقدم للأبطال",
    "check_in": "التسجيل", "alliance_deals": "صفقات الحلف", "wish_enabled": "أمنية",
}

WISH_TYPES = {"القمح": "wheat", "الخشب": "wood", "الحديد": "iron", "الحبوب": "grain"}

DEFAULT_QUEST_SETTINGS = {
    "confrontations": True, "pearl_donation": False, "craft_traps": False,
    "alliance_donation": True, "claim_rewards": True, "heal_wounded": True,
    "advanced_hero_summon": False, "check_in": True, "alliance_deals": False,
    "wish_enabled": True, "use_all_free_wishes": True, "wish_type": "القمح",
}

BUILDING_LABELS = {"farm": "المزرعة", "iron_mine": "منجم الحديد", "training_camp": "معسكر التجنيد",
                   "sawmill": "المنشرة", "healing_tent": "خيمة العلاج"}

DEFAULT_MAP_SETTINGS = {
    "building_counts": {k: 0 for k in BUILDING_LABELS},
    "gained_power": 0,
    "hell_event_points": 0,
    "skipped_buildings": [],
}


@contextmanager
def connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def now_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def fmt_dt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def parse_dt(text):
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def init_db():
    with DB_LOCK, connect() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
            CREATE TABLE IF NOT EXISTS castles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                castle_name TEXT NOT NULL,
                igg_id TEXT NOT NULL UNIQUE,
                expires_at TEXT,
                is_running INTEGER NOT NULL DEFAULT 0,
                quest_settings_json TEXT,
                map_settings_json TEXT,
                device_serial TEXT
            );
            CREATE TABLE IF NOT EXISTS codes (
                code TEXT PRIMARY KEY,
                castle_name TEXT NOT NULL,
                igg_id TEXT NOT NULL,
                days INTEGER NOT NULL,
                used_by INTEGER,
                used_at TEXT
            );
        """)
        cols = [r["name"] for r in c.execute("PRAGMA table_info(castles)")]
        if "device_serial" not in cols:
            c.execute("ALTER TABLE castles ADD COLUMN device_serial TEXT")
        c.execute("UPDATE castles SET is_running = 0")


def _load_json(text, default):
    try:
        data = json.loads(text) if text else {}
    except (TypeError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def row_to_castle(row):
    if row is None:
        return None
    castle = dict(row)
    qs = dict(DEFAULT_QUEST_SETTINGS)
    qs.update(_load_json(castle.get("quest_settings_json"), {}))
    ms = json.loads(json.dumps(DEFAULT_MAP_SETTINGS))
    stored = _load_json(castle.get("map_settings_json"), {})
    for key, val in stored.items():
        if key == "building_counts" and isinstance(val, dict):
            ms["building_counts"].update(val)
        else:
            ms[key] = val
    castle["quest_settings"] = qs
    castle["map_settings"] = ms
    return castle


def db_get_castle(castle_id):
    with DB_LOCK, connect() as c:
        return row_to_castle(c.execute("SELECT * FROM castles WHERE id=?", (castle_id,)).fetchone())


def db_list_castles(owner_id=None):
    with DB_LOCK, connect() as c:
        if owner_id is None:
            rows = c.execute("SELECT * FROM castles ORDER BY id").fetchall()
        else:
            rows = c.execute("SELECT * FROM castles WHERE owner_id=? ORDER BY id", (owner_id,)).fetchall()
    return [row_to_castle(r) for r in rows]


def visible_castles(uid):
    return db_list_castles() if is_admin(uid) else db_list_castles(uid)


def can_manage(uid, castle):
    return castle is not None and (is_admin(uid) or castle["owner_id"] == uid)


def db_set_running(castle_id, running):
    with DB_LOCK, connect() as c:
        c.execute("UPDATE castles SET is_running=? WHERE id=?", (1 if running else 0, castle_id))


def db_set_device(castle_id, serial):
    with DB_LOCK, connect() as c:
        c.execute("UPDATE castles SET device_serial=? WHERE id=?", (serial or None, castle_id))


def db_save_quest_settings(castle_id, settings):
    with DB_LOCK, connect() as c:
        c.execute("UPDATE castles SET quest_settings_json=? WHERE id=?",
                  (json.dumps(settings, ensure_ascii=False), castle_id))


def db_save_skipped(castle_id, skipped):
    with DB_LOCK, connect() as c:
        row = c.execute("SELECT * FROM castles WHERE id=?", (castle_id,)).fetchone()
        castle = row_to_castle(row)
        if not castle:
            return
        ms = castle["map_settings"]
        ms["skipped_buildings"] = skipped
        c.execute("UPDATE castles SET map_settings_json=? WHERE id=?",
                  (json.dumps(ms, ensure_ascii=False), castle_id))


def db_bump_stats(castle_id, building_key=None, power=0, hell=0):
    """Atomically add to the counters shown in the WebApp (never touches skipped_buildings)."""
    with DB_LOCK, connect() as c:
        castle = row_to_castle(c.execute("SELECT * FROM castles WHERE id=?", (castle_id,)).fetchone())
        if not castle:
            return
        ms = castle["map_settings"]
        if building_key:
            counts = ms["building_counts"]
            counts[building_key] = int(counts.get(building_key, 0)) + 1
        ms["gained_power"] = int(ms.get("gained_power", 0)) + int(power)
        ms["hell_event_points"] = int(ms.get("hell_event_points", 0)) + int(hell)
        c.execute("UPDATE castles SET map_settings_json=? WHERE id=?",
                  (json.dumps(ms, ensure_ascii=False), castle_id))


def subscription_info(castle):
    """Dynamic status: نشط / قرب يخلص / منتهي"""
    exp = parse_dt(castle.get("expires_at"))
    if exp is None or exp <= now_utc():
        return {"status": "منتهي", "state": "expired", "days_left": 0, "expires_at": castle.get("expires_at")}
    remaining = exp - now_utc()
    days_left = remaining.days + (1 if remaining.seconds else 0)
    if remaining <= timedelta(days=3):
        return {"status": "قرب يخلص", "state": "soon", "days_left": days_left, "expires_at": fmt_dt(exp)}
    return {"status": "نشط", "state": "active", "days_left": days_left, "expires_at": fmt_dt(exp)}


CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def db_create_code(castle_name, igg_id, days):
    with DB_LOCK, connect() as c:
        for _ in range(20):
            code = "-".join("".join(secrets.choice(CODE_ALPHABET) for _ in range(4)) for _ in range(3))
            if not c.execute("SELECT 1 FROM codes WHERE code=?", (code,)).fetchone():
                c.execute("INSERT INTO codes(code, castle_name, igg_id, days) VALUES (?,?,?,?)",
                          (code, castle_name, igg_id, int(days)))
                return code
    raise RuntimeError("could not generate a unique code")


def db_redeem_code(user_id, raw_code):
    code = re.sub(r"\s+", "", str(raw_code or "")).upper()
    if not code:
        return False, "أدخل الكود أولًا.", None
    with DB_LOCK, connect() as c:
        row = c.execute("SELECT * FROM codes WHERE code=?", (code,)).fetchone()
        if not row:
            return False, "الكود غير صحيح.", None
        if row["used_by"] is not None:
            return False, "هذا الكود مستخدم من قبل.", None
        existing = c.execute("SELECT * FROM castles WHERE igg_id=?", (row["igg_id"],)).fetchone()
        now = now_utc()
        if existing and existing["owner_id"] != user_id:
            return False, "هذه القلعة مسجلة لمستخدم آخر.", None
        if existing:
            base = parse_dt(existing["expires_at"]) or now
            base = max(base, now)
            new_exp = base + timedelta(days=row["days"])
            c.execute("UPDATE castles SET expires_at=?, castle_name=? WHERE id=?",
                      (fmt_dt(new_exp), row["castle_name"], existing["id"]))
            castle_id = existing["id"]
        else:
            new_exp = now + timedelta(days=row["days"])
            cur = c.execute(
                "INSERT INTO castles(owner_id, castle_name, igg_id, expires_at, is_running,"
                " quest_settings_json, map_settings_json) VALUES (?,?,?,?,0,?,?)",
                (user_id, row["castle_name"], row["igg_id"], fmt_dt(new_exp),
                 json.dumps(DEFAULT_QUEST_SETTINGS, ensure_ascii=False),
                 json.dumps(DEFAULT_MAP_SETTINGS, ensure_ascii=False)))
            castle_id = cur.lastrowid
        c.execute("UPDATE codes SET used_by=?, used_at=? WHERE code=?", (user_id, fmt_dt(now), code))
    return True, f"تم تفعيل الكود لمدة {row['days']} يومًا على القلعة {row['castle_name']} ({row['igg_id']}).", castle_id


# ==========================================================================
# 3. ADB + TEMPLATE MATCHING
# ==========================================================================
class AdbError(Exception):
    pass


class StopRequested(Exception):
    pass


class SubscriptionExpired(Exception):
    pass


class StepFailed(Exception):
    pass


class AdbController:
    def __init__(self, serial=None):
        self._fixed = serial or None      # serial this controller is bound to (None = default / auto)
        self._serial = self._fixed
        self._lock = threading.Lock()

    @property
    def adb_path(self):
        return CFG["adb_path"] or "adb"

    def _serial_args(self):
        serial = self._serial or self._fixed or CFG["device_serial"]
        return ["-s", serial] if serial else []

    def _run_raw(self, cmd, timeout):
        try:
            return subprocess.run(cmd, capture_output=True, timeout=timeout)
        except FileNotFoundError:
            raise AdbError(f"لم يتم العثور على ADB في المسار: {self.adb_path}")
        except subprocess.TimeoutExpired:
            raise AdbError("انتهت مهلة أمر ADB (الجهاز لا يستجيب).")
        except OSError as exc:
            raise AdbError(f"تعذر تشغيل ADB: {exc}")

    def run(self, *args, timeout=30, binary=False):
        proc = self._run_raw([self.adb_path] + self._serial_args() + list(args), timeout)
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode(errors="ignore").strip()
            raise AdbError(err or f"فشل أمر ADB: {' '.join(args)}")
        return proc.stdout if binary else proc.stdout.decode(errors="ignore")

    def is_connected(self):
        """Returns (ok, message). Tries `adb connect` first for network serials (ip:port)."""
        serial = self._fixed or CFG["device_serial"]
        try:
            if serial and ":" in serial:
                self._run_raw([self.adb_path, "connect", serial], 15)
            proc = self._run_raw([self.adb_path, "devices"], 15)
        except AdbError as exc:
            return False, str(exc)
        devices = []
        for line in proc.stdout.decode(errors="ignore").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2:
                devices.append((parts[0], parts[1]))
        if serial:
            for dev, state in devices:
                if dev == serial:
                    if state == "device":
                        self._serial = serial
                        return True, "متصل"
                    return False, f"حالة الجهاز {serial}: {state}"
            return False, f"الجهاز {serial} غير موجود في قائمة ADB."
        ready = [d for d, s in devices if s == "device"]
        if ready:
            self._serial = ready[0]
            return True, "متصل"
        if devices:
            return False, f"الجهاز موجود لكن حالته: {devices[0][1]}"
        return False, "لا يوجد أي جهاز متصل عبر ADB."

    def screencap(self):
        data = self.run("exec-out", "screencap", "-p", timeout=30, binary=True)
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR) if data else None
        if img is None:
            raise AdbError("فشل التقاط الشاشة من الجهاز.")
        return img

    def tap(self, x, y):
        self.run("shell", "input", "tap", str(int(x)), str(int(y)), timeout=15)

    def swipe(self, x1, y1, x2, y2, ms=400):
        self.run("shell", "input", "swipe", str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)),
                 str(int(ms)), timeout=15)

    def key(self, code):
        self.run("shell", "input", "keyevent", str(code), timeout=15)

    def launch(self, package):
        self.run("shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1", timeout=30)

    def is_app_foreground(self, package):
        out = self.run("shell", "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'", timeout=20)
        return package in out


adb = AdbController()          # default controller (auto-selects when exactly one device is connected)
_ADB_CACHE = {}
_ADB_CACHE_LOCK = threading.Lock()


def get_adb(serial):
    """One controller per device serial (None -> default controller)."""
    if not serial:
        return adb
    with _ADB_CACHE_LOCK:
        if serial not in _ADB_CACHE:
            _ADB_CACHE[serial] = AdbController(serial)
        return _ADB_CACHE[serial]


def list_devices():
    """[(serial, state)] from `adb devices`. Raises AdbError if adb cannot run."""
    proc = adb._run_raw([adb.adb_path, "devices"], 15)
    out = []
    for line in proc.stdout.decode(errors="ignore").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            out.append((parts[0], parts[1]))
    return out


def resolve_serial(castle):
    """Which device runs this castle? Returns (serial_or_None, error_text_or_None)."""
    serial = (castle or {}).get("device_serial") or CFG["device_serial"]
    if serial:
        return serial, None
    try:
        ready = [d for d, st in list_devices() if st == "device"]
    except AdbError:
        return None, None            # the session itself will report the ADB problem clearly
    if len(ready) == 1:
        return ready[0], None
    if len(ready) > 1:
        return None, ("يوجد أكثر من جهاز متصل. حدّد جهاز القلعة بالأمر:\n/setdevice رقم_القلعة SERIAL\n"
                      "الأجهزة: " + ", ".join(ready))
    return None, None


class TemplateMatcher:
    def __init__(self):
        self._cache = {}

    def _path(self, name):
        rel = CFG["templates"].get(name) or os.path.join("templates", f"{name}.png")
        return rel if os.path.isabs(rel) else os.path.join(BASE_DIR, rel)

    def load(self, name):
        path = self._path(name)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return None
        cached = self._cache.get(name)
        if cached and cached[0] == mtime:
            return cached[1]
        img = imread_unicode(path)
        if img is None or img.size == 0:
            return None
        self._cache[name] = (mtime, img)
        return img

    def find(self, screen, name, threshold=None):
        """Returns (cx, cy, score) of the best match or None."""
        tpl = self.load(name)
        if tpl is not None and screen is not None:
            ref = CFG["template_ref"].get(name)
            if ref and len(ref) == 2 and ref[0] and screen.shape[1] != ref[0]:
                scale = screen.shape[1] / float(ref[0])
                nw, nh = max(1, int(round(tpl.shape[1] * scale))), max(1, int(round(tpl.shape[0] * scale)))
                tpl = cv2.resize(tpl, (nw, nh), interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
        if not (screen is not None and tpl is not None
                and tpl.shape[0] <= screen.shape[0] and tpl.shape[1] <= screen.shape[1]):
            return None
        if tpl.shape[0] < 4 or tpl.shape[1] < 4 or float(tpl.std()) < 1.0:
            return None  # empty / flat template: matchTemplate would return meaningless scores
        result = cv2.matchTemplate(screen, tpl, cv2.TM_CCOEFF_NORMED)
        _min, best, _minloc, best_loc = cv2.minMaxLoc(result)
        if not np.isfinite(best):
            return None
        thr = CFG["match_threshold"] if threshold is None else threshold
        if best >= thr:
            return (best_loc[0] + tpl.shape[1] // 2, best_loc[1] + tpl.shape[0] // 2, float(best))
        return None


matcher = TemplateMatcher()


# ==========================================================================
# 4. QUEST FLOWS (data driven; override any of them in config.json -> "quest_flows")
# ==========================================================================
# step types: tap | scroll_find | tap_xy | wait | close | key | if
DEFAULT_QUEST_FLOWS = {
    "confrontations": {"label": "خوض المواجهات", "screen": "quests", "steps": [
        {"scroll_find": "quest_confrontations", "dx": 0.33},
        {"wait": 3},
        {"tap": "auto_attack_btn", "optional": True, "timeout": 4},
        {"tap": "attack_btn", "optional": True, "timeout": 3},
        {"tap": "confirm_btn", "optional": True, "timeout": 3},
        {"wait": 20},
        {"close": True}]},
    "pearl_donation": {"label": "تبرع لؤلؤ", "screen": "quests", "steps": [
        {"scroll_find": "quest_pearl_donation", "dx": 0.33},
        {"wait": 2},
        {"tap": "donate_btn", "optional": True, "repeat": 5},
        {"close": True}]},
    "craft_traps": {"label": "صنع أفخاخ", "screen": "quests", "steps": [
        {"scroll_find": "quest_craft_traps", "dx": 0.33},
        {"wait": 2},
        {"tap": "craft_btn", "optional": True, "repeat": 3},
        {"tap": "confirm_btn", "optional": True, "timeout": 3},
        {"close": True}]},
    "alliance_donation": {"label": "تبرع للحلف", "screen": "quests", "steps": [
        {"scroll_find": "quest_alliance_donation", "dx": 0.33},
        {"wait": 2},
        {"tap": "donate_btn", "optional": True, "repeat": 10},
        {"close": True}]},
    "heal_wounded": {"label": "معالجة الجنود الجرحى", "screen": "quests", "steps": [
        {"scroll_find": "quest_heal_wounded", "dx": 0.33},
        {"wait": 2},
        {"tap": "heal_btn", "optional": True},
        {"tap": "confirm_btn", "optional": True, "timeout": 3},
        {"close": True}]},
    "advanced_hero_summon": {"label": "السحب المتقدم للأبطال", "screen": "quests", "steps": [
        {"scroll_find": "quest_advanced_hero_summon", "dx": 0.33},
        {"wait": 2},
        {"tap": "summon_btn", "optional": True},
        {"tap": "confirm_btn", "optional": True, "timeout": 3},
        {"wait": 3},
        {"close": True}]},
    "check_in": {"label": "التسجيل", "screen": "quests", "steps": [
        {"scroll_find": "quest_check_in", "dx": 0.33},
        {"wait": 2},
        {"tap": "checkin_btn", "optional": True},
        {"close": True}]},
    "alliance_deals": {"label": "صفقات الحلف", "screen": "quests", "steps": [
        {"scroll_find": "quest_alliance_deals", "dx": 0.33},
        {"wait": 2},
        {"tap": "deal_btn", "optional": True, "repeat": 3},
        {"close": True}]},
    "wish_enabled": {"label": "أمنية", "screen": "city", "steps": [
        {"tap_xy": "wish_building_pos"},
        {"wait": 1},
        {"tap": "wish_btn", "timeout": 4},
        {"wait": 1.5},
        {"tap": "wish_type_{wish_type}", "optional": True, "timeout": 3},
        {"if": "use_all_free_wishes",
         "then": [{"tap": "wish_free_btn", "optional": True, "repeat": 10}],
         "else": [{"tap": "wish_free_btn", "optional": True}]},
        {"tap": "confirm_btn", "optional": True, "timeout": 3},
        {"close": True}]},
    "claim_rewards": {"label": "استلام الجوائز", "screen": "quests", "steps": [
        {"tap": "claim_btn", "optional": True, "repeat": 15},
        {"close": True}]},
}


def get_flows():
    flows = json.loads(json.dumps(DEFAULT_QUEST_FLOWS))
    for key, flow in (CFG.get("quest_flows") or {}).items():
        if isinstance(flow, dict) and isinstance(flow.get("steps"), list):
            base = flows.get(key, {"label": QUEST_LABELS.get(key, key), "screen": "quests"})
            base.update(flow)
            flows[key] = base
    return flows


# (key, tab template, stat key, Arabic label)
MAP_TARGETS = [
    ("rebels", "rebels_tab", None, "المتمردين"),
    ("training_camps", "training_camps_tab", "training_camp", "معسكر التجنيد"),
    ("farms", "farms_tab", "farm", "المزرعة"),
    ("sawmills", "sawmills_tab", "sawmill", "المنشرة"),
    ("mines", "mines_tab", "iron_mine", "منجم الحديد"),
    ("raiders", "raiders_tab", None, "الغزاة"),
]


class _Ctx(dict):
    def __missing__(self, key):
        return "{" + key + "}"


# ==========================================================================
# 5. GAME ENGINE
# ==========================================================================
class GameBot:
    """Runs the actions of ONE session. Raises StopRequested when the stop flag is set."""

    def __init__(self, castle_id, stop_event, expires_at, device):
        self.adb = device
        self.castle_id = castle_id
        self.stop = stop_event
        self.expires_at = expires_at
        self.W, self.H = 1080, 1920
        self.log = logging.getLogger(f"hq.engine.{castle_id}")

    # ---- basic helpers -------------------------------------------------
    def check_stop(self):
        if self.stop.is_set():
            raise StopRequested()
        if self.expires_at is not None and now_utc() >= self.expires_at:
            raise SubscriptionExpired()

    def sleep(self, seconds):
        end = time.time() + max(0.0, float(seconds))
        while True:
            self.check_stop()
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(0.25, left))

    def screen(self):
        self.check_stop()
        img = self.adb.screencap()
        self.H, self.W = img.shape[:2]
        return img

    def find(self, name, threshold=None):
        return matcher.find(self.screen(), name, threshold)

    def tap_norm(self, nx, ny):
        self.adb.tap(nx * self.W, ny * self.H)

    def tap_template(self, name, timeout=5.0, dx=0.0, dy=0.0):
        end = time.time() + max(0.0, float(timeout))
        while True:
            hit = self.find(name)
            if hit:
                self.adb.tap(hit[0] + dx * self.W, hit[1] + dy * self.H)
                self.sleep(CFG["step_delay"])
                return True
            if time.time() >= end:
                return False
            self.sleep(0.7)

    def close_popups(self, max_rounds=5):
        for _ in range(max_rounds):
            hit = self.find("close_x")
            if not hit:
                return
            self.adb.tap(hit[0], hit[1])
            self.sleep(0.8)

    def scroll_find(self, name, dx=0.0, dy=0.0, swipes=6):
        """Scrolls a list looking for a template; taps it (with offset) when found."""
        def look():
            hit = self.find(name)
            if hit:
                self.adb.tap(hit[0] + dx * self.W, hit[1] + dy * self.H)
                self.sleep(CFG["step_delay"])
                return True
            return False

        if look():
            return True
        for _ in range(swipes):                       # scroll down the list
            self.adb.swipe(self.W * 0.5, self.H * 0.75, self.W * 0.5, self.H * 0.35, 450)
            self.sleep(0.8)
            if look():
                return True
        for _ in range(swipes * 2):                   # go back up (covers earlier rows)
            self.adb.swipe(self.W * 0.5, self.H * 0.35, self.W * 0.5, self.H * 0.75, 450)
            self.sleep(0.8)
            if look():
                return True
        return False

    # ---- generic step interpreter --------------------------------------
    def run_steps(self, steps, ctx):
        for step in steps:
            self.check_stop()
            if "if" in step:
                branch = step.get("then", []) if ctx.get(step["if"]) else step.get("else", [])
                self.run_steps(branch, ctx)
            elif "wait" in step:
                self.sleep(float(step["wait"]))
            elif "close" in step:
                self.close_popups()
            elif "key" in step:
                self.adb.key(step["key"])
                self.sleep(0.8)
            elif "tap_xy" in step:
                pos = step["tap_xy"]
                if isinstance(pos, str):
                    pos = CFG.get(pos) or [0.5, 0.5]
                self.tap_norm(float(pos[0]), float(pos[1]))
                self.sleep(CFG["step_delay"])
            elif "scroll_find" in step:
                name = str(step["scroll_find"]).format_map(_Ctx(ctx))
                ok = self.scroll_find(name, float(step.get("dx", 0)), float(step.get("dy", 0)),
                                      int(step.get("swipes", 6)))
                if not ok and not step.get("optional"):
                    raise StepFailed(f"لم يتم العثور على «{name}» في قائمة المهام")
            elif "tap" in step:
                name = str(step["tap"]).format_map(_Ctx(ctx))
                repeat = max(1, int(step.get("repeat", 1)))
                timeout = float(step.get("timeout", 5))
                done = 0
                for i in range(repeat):
                    if not self.tap_template(name, timeout if i == 0 else 2.0,
                                             float(step.get("dx", 0)), float(step.get("dy", 0))):
                        break
                    done += 1
                if done == 0 and not step.get("optional"):
                    raise StepFailed(f"لم يتم العثور على «{name}»")

    # ---- navigation ------------------------------------------------------
    def ensure_game(self):
        package = CFG["game_package"]
        if not package:
            return
        if self.adb.is_app_foreground(package):
            return
        self.log.info("game not in foreground - launching %s", package)
        self.adb.launch(package)
        self.sleep(CFG["app_launch_wait"])
        self.close_popups()

    def go_city(self):
        self.close_popups()
        if self.tap_template("city_btn", timeout=1.5):
            self.sleep(2)

    def enter_screen(self, screen_name):
        if screen_name == "quests":
            self.close_popups()
            if not self.find("daily_quests_tab"):
                self.tap_template("quests_btn", timeout=4)
                self.sleep(1.5)
            if not self.tap_template("daily_quests_tab", timeout=4):
                raise StepFailed("تعذر فتح شاشة المهام اليومية")
            self.sleep(1)
        else:
            self.go_city()

    # ---- daily quests ----------------------------------------------------
    def collect_resources(self):
        self.go_city()
        for pos in CFG["building_positions"]:
            self.tap_norm(float(pos[0]), float(pos[1]))
            self.sleep(1.0)
            self.tap_template("collect_btn", timeout=2.5)
            self.close_popups(2)

    def run_daily_quests(self):
        castle = db_get_castle(self.castle_id)
        qs = castle["quest_settings"]
        ctx = {k: bool(v) for k, v in qs.items() if isinstance(v, bool)}
        ctx["wish_type"] = WISH_TYPES.get(qs.get("wish_type"), "wheat")
        flows = get_flows()
        problems = []
        if CFG["collect_resources"]:
            self.collect_resources()
        enabled = [k for k in QUEST_ORDER if qs.get(k)]
        if not enabled:
            return ["لا توجد مهام يومية مفعّلة في الإعدادات."]
        for key in enabled:
            flow = flows.get(key)
            if not flow:
                continue
            self.check_stop()
            try:
                self.enter_screen(flow.get("screen", "quests"))
                self.run_steps(flow["steps"], ctx)
                if key == "heal_wounded":
                    db_bump_stats(self.castle_id, "healing_tent")
                self.log.info("quest done: %s", key)
            except StepFailed as exc:
                problems.append(f"{flow.get('label', key)}: {exc}")
            finally:
                try:
                    self.close_popups(3)
                except (AdbError, StopRequested, SubscriptionExpired):
                    raise
        return problems

    # ---- map -----------------------------------------------------------
    @staticmethod
    def _norm(text):
        return str(text).strip().lower()

    def run_map_tasks(self):
        castle = db_get_castle(self.castle_id)
        skipped = {self._norm(s) for s in castle["map_settings"].get("skipped_buildings", [])}
        targets = []
        for key, tab, stat, label in MAP_TARGETS:
            names = {self._norm(key), self._norm(label), self._norm(tab)}
            if stat:
                names |= {self._norm(stat), self._norm(BUILDING_LABELS.get(stat, ""))}
            if names & skipped:
                continue
            targets.append((key, tab, stat, label))
        if not targets:
            return ["كل أهداف الخريطة موجودة في قائمة التخطي."]
        problems, failed = [], set()
        self.go_city()
        for _round in range(max(1, int(CFG["map_rounds"]))):
            for key, tab, stat, label in targets:
                if key in failed:
                    continue
                self.check_stop()
                try:
                    self.map_attack(tab, label)
                    db_bump_stats(self.castle_id, stat, CFG["power_per_attack"], CFG["hell_points_per_attack"])
                except StepFailed as exc:
                    failed.add(key)
                    problems.append(f"الخريطة - {label}: {exc}")
        self.go_city()
        return problems

    def map_attack(self, tab, label):
        if not self.find("search_btn"):
            self.tap_template("map_btn", timeout=3)
            self.sleep(2)
        if not self.tap_template(tab, timeout=5):
            raise StepFailed(f"لم يتم العثور على تبويب {label}")
        for _ in range(max(0, int(CFG["map_level_clicks"]))):
            self.tap_template("level_plus_btn", timeout=2)
        if not self.tap_template("search_btn", timeout=5):
            raise StepFailed("لم يتم العثور على زر البحث")
        self.sleep(3.5)
        mode = CFG["map_attack_mode"]
        order = {"auto": ["auto_attack_btn", "attack_btn"], "x4": ["attack_x4_btn", "attack_btn"]}.get(mode, ["attack_btn"])
        if not any(self.tap_template(name, timeout=5) for name in order):
            self.close_popups()
            raise StepFailed("لم يتم العثور على زر الهجوم")
        self.tap_template("confirm_btn", timeout=2)
        self.sleep(CFG["map_wait_seconds"])
        self.close_popups(2)


# ==========================================================================
# 6. NOTIFICATIONS + SESSION MANAGER
# ==========================================================================
def send_safe(chat_id, text, **kwargs):
    try:
        return bot.send_message(chat_id, text, **kwargs)
    except Exception as exc:
        log.warning("send_message to %s failed: %s", chat_id, exc)
        return None


def notify_castle(castle, text):
    recipients = {castle["owner_id"]}
    if CFG["notify_chat_id"]:
        recipients.add(CFG["notify_chat_id"])
    for chat_id in recipients:
        send_safe(chat_id, text)


def castle_line(castle):
    return f"القلعة: {castle['castle_name']} ({castle['igg_id']})"


def txt_start(castle, task_description):
    return f"🔵 بدأ التشغيل\n\n{castle_line(castle)}\nبدأ البوت الآن تنفيذ {task_description}."


def txt_done(castle, summary_title, seconds):
    minutes, secs = divmod(int(seconds), 60)
    return (f"✅ اكتمل {summary_title}\n\n{castle_line(castle)}\n"
            f"المدة الإجمالية: {minutes} دقيقة و{secs} ثانية\n\nيمكنك الآن فتح اللعبة 🎮")


MODE_TEXT = {
    "quests": ("المهام اليومية", "تنفيذ المهام اليومية"),
    "map": ("مهام الخريطة", "تنفيذ مهام الخريطة"),
    "all": ("المهام اليومية ومهام الخريطة", "تنفيذ المهام اليومية ومهام الخريطة"),
}


class Session(threading.Thread):
    def __init__(self, manager, castle_id, mode, stop_event, serial):
        super().__init__(name=f"session-{castle_id}", daemon=True)
        self.manager, self.castle_id, self.mode, self.stop_event = manager, castle_id, mode, stop_event
        self.device = get_adb(serial)

    def run(self):
        started = time.time()
        castle = db_get_castle(self.castle_id)
        if not castle:
            self.manager.finish(self.castle_id)
            return
        task_description, summary_title = MODE_TEXT[self.mode]
        elapsed = lambda: time.time() - started
        try:
            ok, why = self.device.is_connected()
            if not ok:
                notify_castle(castle, f"⚠️ تعذر بدء التشغيل\n\n{castle_line(castle)}\n"
                                      f"السبب: الجهاز غير متصل عبر ADB.\n{why}\n\n"
                                      "تأكد من اتصال الجهاز أو المحاكي ثم أعد المحاولة.")
                return
            notify_castle(castle, txt_start(castle, task_description))
            engine = GameBot(self.castle_id, self.stop_event, parse_dt(castle["expires_at"]), self.device)
            engine.ensure_game()
            problems = []
            if self.mode in ("quests", "all"):
                problems += engine.run_daily_quests()
            if self.mode in ("map", "all"):
                problems += engine.run_map_tasks()
            if problems:
                notify_castle(castle, "⚠️ ملاحظات أثناء التشغيل\n\n" + "\n".join(f"• {p}" for p in problems[:15]))
            notify_castle(castle, txt_done(castle, summary_title, elapsed()))
        except StopRequested:
            m, s = divmod(int(elapsed()), 60)
            notify_castle(castle, f"⏹ تم إيقاف التشغيل بناءً على طلبك\n\n{castle_line(castle)}\n"
                                  f"المدة قبل الإيقاف: {m} دقيقة و{s} ثانية")
        except SubscriptionExpired:
            notify_castle(castle, f"⛔ توقف التشغيل لانتهاء الاشتراك\n\n{castle_line(castle)}\n"
                                  "فعّل كودًا جديدًا لمتابعة التشغيل.")
        except AdbError as exc:
            connected, _msg = self.device.is_connected()
            m, s = divmod(int(elapsed()), 60)
            if not connected:
                notify_castle(castle, f"⚠️ توقف التشغيل بسبب انقطاع الاتصال بالجهاز\n\n{castle_line(castle)}\n"
                                      f"المدة قبل التوقف: {m} دقيقة و{s} ثانية\n"
                                      "أعد توصيل الجهاز ثم شغّل الجلسة من جديد.")
            else:
                notify_castle(castle, f"❌ توقف التشغيل بسبب خطأ في ADB\n\n{castle_line(castle)}\n{str(exc)[:300]}")
        except Exception as exc:
            log.error("session crashed:\n%s", traceback.format_exc())
            notify_castle(castle, f"❌ حدث خطأ غير متوقع أثناء التشغيل\n\n{castle_line(castle)}\n{str(exc)[:300]}")
        finally:
            self.manager.finish(self.castle_id)


class SessionManager:
    """Several castles can run at the same time as long as they use DIFFERENT devices."""

    def __init__(self):
        self._sessions = {}        # castle_id -> (thread, stop_event, device_key)
        self._lock = threading.Lock()
        self._device_locks = {}    # device_key -> Lock  (one session per device)

    def running_ids(self):
        with self._lock:
            return list(self._sessions.keys())

    def is_running(self, castle_id):
        with self._lock:
            return castle_id in self._sessions

    def device_busy(self, serial):
        key = serial or "default"
        with self._lock:
            return any(item[2] == key for item in self._sessions.values())

    def start(self, castle_id, mode="all"):
        if mode not in MODE_TEXT:
            mode = "all"
        castle = db_get_castle(castle_id)
        if not castle:
            return False, "القلعة غير موجودة."
        if subscription_info(castle)["state"] == "expired":
            return False, "⛔ انتهى اشتراك هذه القلعة. فعّل كودًا جديدًا لتتمكن من التشغيل."
        serial, err = resolve_serial(castle)
        if err:
            return False, err
        key = serial or "default"
        with self._lock:
            if castle_id in self._sessions:
                return False, "هذه القلعة تعمل بالفعل."
            dev_lock = self._device_locks.setdefault(key, threading.Lock())
            if not dev_lock.acquire(blocking=False):
                return False, "⏳ الجهاز مشغول بجلسة قلعة أخرى حاليًا."
            stop_event = threading.Event()
            thread = Session(self, castle_id, mode, stop_event, serial)
            self._sessions[castle_id] = (thread, stop_event, key)
        db_set_running(castle_id, True)
        thread.start()
        return True, "▶️ تم بدء الجلسة، سيصلك إشعار بالتقدم."

    def stop(self, castle_id):
        with self._lock:
            item = self._sessions.get(castle_id)
        if not item:
            return False, "لا توجد جلسة تعمل لهذه القلعة."
        item[1].set()
        return True, "⏹ تم إرسال طلب الإيقاف."

    def finish(self, castle_id):
        with self._lock:
            removed = self._sessions.pop(castle_id, None)
            if removed:
                self._device_locks[removed[2]].release()
        db_set_running(castle_id, False)


manager = SessionManager()


def live_shot(chat_id, castle=None):
    """Sends a live screenshot of the castle's device (or the only connected device)."""
    serial, err = resolve_serial(castle)
    if err:
        send_safe(chat_id, f"⚠️ {err}")
        return False
    device = get_adb(serial)
    ok, why = device.is_connected()
    if not ok:
        send_safe(chat_id, f"⚠️ تعذر التقاط الشاشة: {why}")
        return False
    try:
        img = device.screencap()
        done, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not done:
            raise AdbError("فشل ترميز الصورة.")
        bio = io.BytesIO(buf.tobytes())
        bio.name = "shot.jpg"
        bot.send_photo(chat_id, bio, caption=f"📸 لقطة مباشرة - {datetime.now().strftime('%H:%M:%S')}")
        return True
    except AdbError as exc:
        send_safe(chat_id, f"⚠️ تعذر التقاط الشاشة: {exc}")
    except Exception as exc:
        log.warning("live_shot failed: %s", exc)
        send_safe(chat_id, "⚠️ حدث خطأ أثناء إرسال اللقطة.")
    return False


# ==========================================================================
# 7. TELEGRAM BOT
# ==========================================================================
STATE_EMOJI = {"active": "🟢", "soon": "🟠", "expired": "🔴"}
HELP_TEXT = (
    "أهلًا بك 👋\n\nالأوامر المتاحة:\n"
    "/panel — لوحة التحكم بالقلاع\n"
    "/run [رقم القلعة] [quests|map|all] — بدء التشغيل\n"
    "/stop [رقم القلعة] — إيقاف التشغيل\n"
    "/shot [رقم القلعة] — لقطة مباشرة من الجهاز\n"
    "/devices — الأجهزة المتصلة وحالتها\n"
    "/status — حالة القلاع والجهاز\n"
    "/redeem الكود — تفعيل كود اشتراك\n"
    "/newcode أيام IGG_ID اسم_القلعة — (للمشرفين) إنشاء كود\n"
    "/setdevice رقم_القلعة SERIAL|auto — (للمشرفين) ربط القلعة بجهاز"
)


def guard(message):
    uid = message.from_user.id
    if not is_allowed(uid):
        bot.reply_to(message, f"⛔ ليس لديك صلاحية استخدام هذا البوت.\nمعرّفك: {uid}")
        return False
    return True


def devices_text():
    try:
        devices = list_devices()
    except AdbError as exc:
        return f"📱 الأجهزة: ⚠️ {exc}"
    assigned = {}
    for c in db_list_castles():
        if c.get("device_serial"):
            assigned.setdefault(c["device_serial"], []).append(f"#{c['id']} {c['castle_name']}")
    lines = ["📱 الأجهزة:"]
    seen = set()
    for serial, state in devices:
        seen.add(serial)
        busy = " — ⚙️ مشغول" if manager.device_busy(serial) else ""
        owner = " ← " + "، ".join(assigned[serial]) if serial in assigned else ""
        lines.append(f"{'✅' if state == 'device' else '❌'} {serial} ({state}){busy}{owner}")
    for serial, names in assigned.items():
        if serial not in seen:
            lines.append(f"⚪ {serial} (غير ظاهر في ADB) ← " + "، ".join(names))
    if len(lines) == 1:
        lines.append("لا يوجد أي جهاز متصل.")
    return "\n".join(lines)


def castle_status_text(castle):
    info = subscription_info(castle)
    running = "⚙️ يعمل الآن" if manager.is_running(castle["id"]) else "⏸ متوقف"
    left = f" — متبقي {info['days_left']} يوم" if info["state"] != "expired" else ""
    device = castle.get("device_serial") or "تلقائي"
    return (f"{STATE_EMOJI[info['state']]} {castle['castle_name']} ({castle['igg_id']}) "
            f"[#{castle['id']}]\nالاشتراك: {info['status']}{left}\nالحالة: {running}\nالجهاز: {device}")


def panel_markup(castles):
    kb = types.InlineKeyboardMarkup()
    for c in castles:
        info = subscription_info(c)
        kb.row(types.InlineKeyboardButton(f"{STATE_EMOJI[info['state']]} {c['castle_name']} ({c['igg_id']})",
                                          callback_data=f"status:{c['id']}"))
        kb.row(types.InlineKeyboardButton("▶️ الكل", callback_data=f"run:{c['id']}:all"),
               types.InlineKeyboardButton("📋 المهام", callback_data=f"run:{c['id']}:quests"),
               types.InlineKeyboardButton("🗺 الخريطة", callback_data=f"run:{c['id']}:map"))
        kb.row(types.InlineKeyboardButton("⏹ إيقاف", callback_data=f"stop:{c['id']}"),
               types.InlineKeyboardButton("📸 لقطة", callback_data=f"shot:{c['id']}"))
    if CFG["webapp_url"].startswith("https://"):
        kb.row(types.InlineKeyboardButton("⚙️ فتح لوحة الإعدادات", web_app=types.WebAppInfo(url=CFG["webapp_url"])))
    return kb


def send_panel(chat_id, uid):
    castles = visible_castles(uid)
    if not castles:
        text = "لا توجد قلاع مسجلة لديك بعد.\nفعّل كود اشتراك بالأمر:\n/redeem CODE"
        send_safe(chat_id, text, reply_markup=panel_markup([]))
        return
    send_safe(chat_id, "🎛 لوحة التحكم\nاختر ما تريد تنفيذه:", reply_markup=panel_markup(castles))


def resolve_castle(uid, token):
    """token: castle id string or None. Returns (castle, error_text)."""
    castles = visible_castles(uid)
    if token is not None:
        castle = db_get_castle(int(token))
        if not can_manage(uid, castle):
            return None, "القلعة غير موجودة أو ليست لك."
        return castle, None
    if len(castles) == 1:
        return castles[0], None
    if not castles:
        return None, "لا توجد قلاع مسجلة لديك. استخدم /redeem لتفعيل كود."
    return None, "لديك أكثر من قلعة، حدّد رقمها (مثال: /run 2) أو استخدم /panel."


@bot.message_handler(commands=["id"])
def cmd_id(message):
    bot.reply_to(message, f"معرّف المستخدم: {message.from_user.id}\nمعرّف المحادثة: {message.chat.id}")


@bot.message_handler(commands=["start"])
def cmd_start(message):
    if guard(message):
        bot.reply_to(message, HELP_TEXT)
        send_panel(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["panel"])
def cmd_panel(message):
    if guard(message):
        send_panel(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["run"])
def cmd_run(message):
    if not guard(message):
        return
    uid = message.from_user.id
    args = message.text.split()[1:]
    mode = next((a.lower() for a in args if a.lower() in MODE_TEXT), "all")
    token = next((a for a in args if a.isdigit()), None)
    castle, err = resolve_castle(uid, token)
    if err:
        bot.reply_to(message, err)
        if "أكثر من قلعة" in err:
            send_panel(message.chat.id, uid)
        return
    ok, msg = manager.start(castle["id"], mode)
    bot.reply_to(message, msg)


@bot.message_handler(commands=["stop"])
def cmd_stop(message):
    if not guard(message):
        return
    uid = message.from_user.id
    args = message.text.split()[1:]
    token = next((a for a in args if a.isdigit()), None)
    if token is None:
        running = [c for c in visible_castles(uid) if manager.is_running(c["id"])]
        if len(running) == 1:
            token = str(running[0]["id"])
        elif not running:
            bot.reply_to(message, "لا توجد جلسة تعمل حاليًا.")
            return
        else:
            bot.reply_to(message, "هناك أكثر من جلسة، حدّد رقم القلعة (مثال: /stop 2).")
            return
    castle, err = resolve_castle(uid, token)
    if err:
        bot.reply_to(message, err)
        return
    ok, msg = manager.stop(castle["id"])
    bot.reply_to(message, msg)


@bot.message_handler(commands=["shot"])
def cmd_shot(message):
    if not guard(message):
        return
    uid = message.from_user.id
    token = next((a for a in message.text.split()[1:] if a.isdigit()), None)
    castle = None
    if token is not None:
        castle, err = resolve_castle(uid, token)
        if err:
            bot.reply_to(message, err)
            return
    threading.Thread(target=live_shot, args=(message.chat.id, castle), daemon=True).start()


@bot.message_handler(commands=["status"])
def cmd_status(message):
    if not guard(message):
        return
    lines = [devices_text()]
    castles = visible_castles(message.from_user.id)
    lines += ["", *(castle_status_text(c) + "\n" for c in castles)] if castles else ["", "لا توجد قلاع مسجلة."]
    bot.reply_to(message, "\n".join(lines).strip())


@bot.message_handler(commands=["devices"])
def cmd_devices(message):
    if guard(message):
        bot.reply_to(message, devices_text())


@bot.message_handler(commands=["setdevice"])
def cmd_setdevice(message):
    if not guard(message):
        return
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "⛔ هذا الأمر للمشرفين فقط.")
        return
    parts = message.text.split()
    usage = "الاستخدام:\n/setdevice رقم_القلعة SERIAL\n/setdevice رقم_القلعة auto  (إلغاء الربط)\nاعرف الأسماء من /devices"
    if len(parts) != 3 or not parts[1].isdigit():
        bot.reply_to(message, usage)
        return
    castle = db_get_castle(int(parts[1]))
    if not castle:
        bot.reply_to(message, "القلعة غير موجودة.")
        return
    serial = parts[2]
    if serial.lower() == "auto":
        db_set_device(castle["id"], None)
        bot.reply_to(message, f"✅ القلعة #{castle['id']} ستختار الجهاز تلقائيًا.")
        return
    if not re.fullmatch(r"[A-Za-z0-9:._\-]{1,64}", serial):
        bot.reply_to(message, "اسم الجهاز غير صالح.\n\n" + usage)
        return
    db_set_device(castle["id"], serial)
    bot.reply_to(message, f"✅ تم ربط القلعة #{castle['id']} ({castle['castle_name']}) بالجهاز {serial}")


@bot.message_handler(commands=["redeem"])
def cmd_redeem(message):
    if not guard(message):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(message, "الاستخدام: /redeem CODE")
        return
    ok, msg, _cid = db_redeem_code(message.from_user.id, parts[1])
    bot.reply_to(message, ("✅ " if ok else "❌ ") + msg)


@bot.message_handler(commands=["newcode"])
def cmd_newcode(message):
    if not guard(message):
        return
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "⛔ هذا الأمر للمشرفين فقط.")
        return
    parts = message.text.split(maxsplit=3)
    usage = "الاستخدام:\n/newcode عدد_الأيام IGG_ID اسم_القلعة\nمثال:\n/newcode 30 123456789 قلعة الفارس"
    if len(parts) < 4 or not parts[1].isdigit() or not (1 <= int(parts[1]) <= 3650):
        bot.reply_to(message, usage)
        return
    igg_id, castle_name = parts[2].strip(), parts[3].strip()[:60]
    if not re.fullmatch(r"[A-Za-z0-9_\-]{3,32}", igg_id):
        bot.reply_to(message, "IGG ID غير صالح (أحرف وأرقام فقط).\n\n" + usage)
        return
    code = db_create_code(castle_name, igg_id, int(parts[1]))
    bot.reply_to(message,
                 f"🔑 تم إنشاء كود جديد\n\n<code>{html.escape(code)}</code>\n\n"
                 f"القلعة: {html.escape(castle_name)} ({html.escape(igg_id)})\nالمدة: {int(parts[1])} يومًا",
                 parse_mode="HTML")


@bot.callback_query_handler(func=lambda call: True)
def on_callback(call):
    uid = call.from_user.id
    if not is_allowed(uid):
        bot.answer_callback_query(call.id, "⛔ ليس لديك صلاحية.", show_alert=True)
        return
    parts = (call.data or "").split(":")
    action = parts[0]
    chat_id = call.message.chat.id if call.message else uid
    try:
        if action == "shot":
            cid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            shot_castle = db_get_castle(cid) if cid else None
            if shot_castle and not can_manage(uid, shot_castle):
                bot.answer_callback_query(call.id, "القلعة غير موجودة أو ليست لك.", show_alert=True)
                return
            bot.answer_callback_query(call.id, "جارٍ التقاط الشاشة...")
            threading.Thread(target=live_shot, args=(chat_id, shot_castle), daemon=True).start()
            return
        castle = db_get_castle(int(parts[1]))
        if not can_manage(uid, castle):
            bot.answer_callback_query(call.id, "القلعة غير موجودة أو ليست لك.", show_alert=True)
            return
        if action == "run":
            ok, msg = manager.start(castle["id"], parts[2] if len(parts) > 2 else "all")
            bot.answer_callback_query(call.id, msg, show_alert=not ok)
        elif action == "stop":
            ok, msg = manager.stop(castle["id"])
            bot.answer_callback_query(call.id, msg, show_alert=not ok)
        elif action == "status":
            bot.answer_callback_query(call.id)
            send_safe(chat_id, castle_status_text(castle))
        else:
            bot.answer_callback_query(call.id)
    except Exception as exc:
        log.warning("callback error: %s", exc)
        try:
            bot.answer_callback_query(call.id, "حدث خطأ، حاول مرة أخرى.", show_alert=True)
        except Exception:
            pass


# ==========================================================================
# 8. FLASK WEBAPP + API
# ==========================================================================
app = Flask(__name__)
app.json.ensure_ascii = False


def validate_init_data(init_data):
    """Validates Telegram WebApp initData and returns the user id (or None)."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received = pairs.pop("hash", None)
        if not received or not CFG["telegram_token"]:
            return None
        check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
        secret = hmac.new(b"WebAppData", CFG["telegram_token"].encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received):
            return None
        if time.time() - int(pairs.get("auth_date", "0")) > 86400:
            return None
        return int(json.loads(pairs.get("user", "{}"))["id"])
    except Exception:
        return None


def api_user():
    """Returns (uid, error_response)."""
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    uid = validate_init_data(init_data) if init_data else None
    if uid is None and CFG["webapp_dev_mode"]:
        dev = request.headers.get("X-Dev-User", "")
        uid = int(dev) if dev.isdigit() else None
    if uid is None:
        return None, (jsonify(error="غير مصرّح: افتح اللوحة من داخل تيليجرام."), 401)
    if not is_allowed(uid):
        return None, (jsonify(error="ليس لديك صلاحية."), 403)
    return uid, None


def castle_public(castle):
    info = subscription_info(castle)
    return {
        "id": castle["id"], "castle_name": castle["castle_name"], "igg_id": castle["igg_id"],
        "expires_at": info["expires_at"], "status": info["status"], "state": info["state"],
        "days_left": info["days_left"], "is_running": manager.is_running(castle["id"]), "device_serial": castle.get("device_serial"),
        "quest_settings": castle["quest_settings"], "map_settings": castle["map_settings"],
    }


def api_castle(uid, castle_id):
    castle = db_get_castle(castle_id)
    if not can_manage(uid, castle):
        return None, (jsonify(error="القلعة غير موجودة."), 404)
    return castle, None


@app.get("/health")
def health():
    return jsonify(status="ok", uptime=int(time.time() - START_TIME), running_sessions=len(manager.running_ids()))


@app.get("/api/castles")
def api_castles():
    uid, err = api_user()
    if err:
        return err
    return jsonify(castles=[castle_public(c) for c in visible_castles(uid)], is_admin=is_admin(uid))


@app.post("/api/castle/<int:castle_id>/quests")
def api_save_quests(castle_id):
    uid, err = api_user()
    if err:
        return err
    castle, err = api_castle(uid, castle_id)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    settings = dict(castle["quest_settings"])
    for key in DEFAULT_QUEST_SETTINGS:
        if key == "wish_type":
            if body.get(key) in WISH_TYPES:
                settings[key] = body[key]
        elif key in body:
            settings[key] = bool(body[key])
    db_save_quest_settings(castle_id, settings)
    return jsonify(ok=True, quest_settings=settings)


@app.post("/api/castle/<int:castle_id>/map")
def api_save_map(castle_id):
    uid, err = api_user()
    if err:
        return err
    castle, err = api_castle(uid, castle_id)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    raw = body.get("skipped_buildings", [])
    skipped = []
    if isinstance(raw, list):
        for item in raw:
            text = str(item).strip()[:40]
            if text and text not in skipped:
                skipped.append(text)
    skipped = skipped[:30]
    db_save_skipped(castle_id, skipped)
    return jsonify(ok=True, skipped_buildings=skipped)


@app.post("/api/castle/<int:castle_id>/run")
def api_run(castle_id):
    uid, err = api_user()
    if err:
        return err
    castle, err = api_castle(uid, castle_id)
    if err:
        return err
    mode = (request.get_json(silent=True) or {}).get("mode", "all")
    ok, msg = manager.start(castle_id, mode)
    return jsonify(ok=ok, message=msg), (200 if ok else 409)


@app.post("/api/castle/<int:castle_id>/stop")
def api_stop(castle_id):
    uid, err = api_user()
    if err:
        return err
    castle, err = api_castle(uid, castle_id)
    if err:
        return err
    ok, msg = manager.stop(castle_id)
    return jsonify(ok=ok, message=msg)


@app.post("/api/castle/<int:castle_id>/shot")
def api_shot(castle_id):
    uid, err = api_user()
    if err:
        return err
    castle, err = api_castle(uid, castle_id)
    if err:
        return err
    threading.Thread(target=live_shot, args=(uid, castle), daemon=True).start()
    return jsonify(ok=True, message="سيتم إرسال اللقطة إلى محادثة تيليجرام.")


@app.post("/api/redeem")
def api_redeem():
    uid, err = api_user()
    if err:
        return err
    code = (request.get_json(silent=True) or {}).get("code", "")
    ok, msg, castle_id = db_redeem_code(uid, code)
    return jsonify(ok=ok, message=msg, castle_id=castle_id), (200 if ok else 400)


INDEX_HTML = r"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>لوحة التحكم</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Tajawal:wght@400;500;700&display=swap" rel="stylesheet">
<style>
:root{--bg:#e9eeec;--card:#fbfdfc;--ink:#14302e;--mute:#5b7370;--line:#c9d6d3;--brand:#0d6b63;--brand-ink:#fff;
--ok:#1b7f4b;--warn:#b86a00;--bad:#b3261e;--r:16px}
@media (prefers-color-scheme:dark){:root{--bg:#0f1b1a;--card:#162826;--ink:#e3f0ee;--mute:#92aeaa;--line:#2a4440;
--brand:#35b4a6;--brand-ink:#06201d;--ok:#5fd08d;--warn:#f0a443;--bad:#ff8a80}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font-family:"Tajawal","Segoe UI",Tahoma,sans-serif;font-size:16px;
padding:12px 12px calc(24px + env(safe-area-inset-bottom))}
main{max-width:560px;margin:0 auto;display:grid;gap:12px}
h1{font-size:20px;margin:6px 4px}
h2{font-size:17px;margin:0 0 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:14px}
.row{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:9px 0;border-bottom:1px solid var(--line)}
.row:last-child{border-bottom:0}
.muted{color:var(--mute);font-size:14px}
.badge{padding:3px 12px;border-radius:999px;font-weight:700;font-size:14px;border:1px solid currentColor}
.s-active{color:var(--ok)}.s-soon{color:var(--warn)}.s-expired{color:var(--bad)}
.stats{display:grid;grid-template-columns:repeat(2,1fr);gap:8px}
.stat{border:1px solid var(--line);border-radius:12px;padding:8px 10px}
.stat b{display:block;font-size:20px}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}
.chip{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);border-radius:999px;padding:4px 6px 4px 12px}
.chip button{border:0;background:transparent;color:var(--bad);font-size:16px;padding:0 4px;cursor:pointer}
input[type=text],select{width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--line);background:var(--bg);
color:var(--ink);font:inherit}
.inline{display:flex;gap:8px}
button.btn{font:inherit;font-weight:700;border:1px solid var(--brand);background:var(--brand);color:var(--brand-ink);
border-radius:12px;padding:10px 14px;cursor:pointer}
button.btn.ghost{background:transparent;color:var(--brand)}
button.btn.danger{background:transparent;color:var(--bad);border-color:var(--bad)}
button.btn:disabled{opacity:.5}
.actions{display:grid;grid-template-columns:repeat(2,1fr);gap:8px}
.actions .wide{grid-column:1/-1}
.sw{appearance:none;width:46px;height:26px;border-radius:999px;background:var(--line);position:relative;flex:none;cursor:pointer;
transition:background .15s}
.sw::after{content:"";position:absolute;top:3px;right:3px;width:20px;height:20px;border-radius:50%;background:#fff;transition:transform .15s}
.sw:checked{background:var(--brand)}.sw:checked::after{transform:translateX(-20px)}
#toast{position:fixed;bottom:calc(18px + env(safe-area-inset-bottom));left:50%;transform:translateX(-50%);background:var(--ink);
color:var(--bg);padding:10px 16px;border-radius:12px;opacity:0;pointer-events:none;transition:opacity .2s;max-width:90%;text-align:center}
#toast.show{opacity:1}
:focus-visible{outline:3px solid var(--brand);outline-offset:2px}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style>
</head>
<body>
<main id="app"><h1>جارٍ التحميل…</h1></main>
<div id="toast" role="status"></div>
<script>
const tg = window.Telegram && window.Telegram.WebApp;
if (tg) { try { tg.ready(); tg.expand(); } catch (e) {} }
const params = new URLSearchParams(location.search);
const QUESTS = [["confrontations","خوض المواجهات"],["pearl_donation","تبرع لؤلؤ"],["craft_traps","صنع أفخاخ"],
 ["alliance_donation","تبرع للحلف"],["claim_rewards","استلام الجوائز"],["heal_wounded","معالجة الجنود الجرحى"],
 ["advanced_hero_summon","السحب المتقدم للأبطال"],["check_in","التسجيل"],["alliance_deals","صفقات الحلف"],["wish_enabled","أمنية"]];
const WISH_TYPES = ["القمح","الخشب","الحديد","الحبوب"];
const BUILDINGS = [["farm","المزرعة"],["iron_mine","منجم الحديد"],["training_camp","معسكر التجنيد"],["sawmill","المنشرة"],["healing_tent","خيمة العلاج"]];
const state = {castles: [], id: null, skipped: []};

function el(tag, props, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k === "class") n.className = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (k === "checked" || k === "value" || k === "disabled") n[k] = v;
    else n.setAttribute(k, v);
  }
  for (const kid of kids.flat()) { if (kid == null) continue; n.append(kid.nodeType ? kid : document.createTextNode(String(kid))); }
  return n;
}
function headers() {
  const h = {"Content-Type": "application/json"};
  if (tg && tg.initData) h["X-Telegram-Init-Data"] = tg.initData;
  const uid = params.get("uid"); if (uid) h["X-Dev-User"] = uid;
  return h;
}
async function api(path, method, body) {
  const r = await fetch(path, {method: method || "GET", headers: headers(), body: body ? JSON.stringify(body) : undefined});
  let data = {}; try { data = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error(data.error || data.message || ("خطأ " + r.status));
  return data;
}
let toastTimer;
function toast(msg) {
  const t = document.getElementById("toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove("show"), 2800);
}
async function act(fn) { try { await fn(); } catch (e) { toast(e.message || "حدث خطأ"); } }
function current() { return state.castles.find(c => c.id === state.id); }

async function load(keep) {
  const data = await api("/api/castles");
  state.castles = data.castles;
  if (!state.castles.find(c => c.id === state.id)) state.id = state.castles.length ? state.castles[0].id : null;
  const c = current(); state.skipped = c ? [...(c.map_settings.skipped_buildings || [])] : [];
  render();
}

function redeemCard() {
  const input = el("input", {type: "text", placeholder: "XXXX-XXXX-XXXX", dir: "ltr", autocomplete: "off"});
  return el("section", {class: "card"}, el("h2", {}, "تفعيل كود اشتراك"),
    el("div", {class: "inline"}, input,
      el("button", {class: "btn", onclick: () => act(async () => {
        const r = await api("/api/redeem", "POST", {code: input.value});
        toast(r.message); if (r.castle_id) state.id = r.castle_id; await load();
      })}, "تفعيل")));
}

function render() {
  const root = document.getElementById("app"); root.replaceChildren();
  root.append(el("h1", {}, "لوحة التحكم"));
  const c = current();
  if (!c) {
    root.append(el("section", {class: "card"}, el("p", {}, "لا توجد قلاع مسجلة بعد. فعّل كود اشتراك للبدء.")), redeemCard());
    return;
  }
  if (state.castles.length > 1) {
    const sel = el("select", {onchange: e => { state.id = Number(e.target.value); const cc = current(); state.skipped = [...(cc.map_settings.skipped_buildings || [])]; render(); }},
      state.castles.map(x => el("option", {value: x.id}, x.castle_name + " (" + x.igg_id + ")")));
    sel.value = String(state.id);
    root.append(el("section", {class: "card"}, sel));
  }
  // subscription + controls
  root.append(el("section", {class: "card"},
    el("div", {class: "row"}, el("div", {}, el("b", {}, c.castle_name), el("div", {class: "muted"}, "IGG: " + c.igg_id)),
      el("span", {class: "badge s-" + c.state}, c.status)),
    el("div", {class: "row"}, el("span", {class: "muted"}, "ينتهي الاشتراك"), el("span", {dir: "ltr"}, c.expires_at || "—")),
    el("div", {class: "row"}, el("span", {class: "muted"}, "الجهاز"), el("span", {dir: "ltr"}, c.device_serial || "تلقائي")),
    el("div", {class: "row"}, el("span", {class: "muted"}, "الحالة"), el("span", {}, c.is_running ? "⚙️ يعمل الآن" : "⏸ متوقف")),
    el("div", {class: "actions", style: "margin-top:10px"},
      el("button", {class: "btn wide", disabled: c.state === "expired" || c.is_running, onclick: () => runMode("all")}, "▶️ تشغيل الكل"),
      el("button", {class: "btn ghost", disabled: c.state === "expired" || c.is_running, onclick: () => runMode("quests")}, "المهام اليومية"),
      el("button", {class: "btn ghost", disabled: c.state === "expired" || c.is_running, onclick: () => runMode("map")}, "الخريطة"),
      el("button", {class: "btn danger", onclick: () => act(async () => { const r = await api("/api/castle/" + c.id + "/stop", "POST"); toast(r.message); setTimeout(() => act(load), 1200); })}, "⏹ إيقاف"),
      el("button", {class: "btn ghost", onclick: () => act(async () => { const r = await api("/api/castle/" + c.id + "/shot", "POST"); toast(r.message); })}, "📸 لقطة")),
    c.state === "expired" ? el("p", {class: "muted"}, "الاشتراك منتهي. فعّل كودًا جديدًا لتتمكن من التشغيل.") : null));
  root.append(mapCard(c), questCard(c), redeemCard());
}

function runMode(mode) { const c = current(); act(async () => {
  try { const r = await api("/api/castle/" + c.id + "/run", "POST", {mode}); toast(r.message); } finally { setTimeout(() => act(load), 1200); } }); }

function mapCard(c) {
  const ms = c.map_settings, counts = ms.building_counts || {};
  const chips = el("div", {class: "chips"});
  const addInput = el("input", {type: "text", placeholder: "اسم المبنى لتخطيه", maxlength: "40"});
  function drawChips() {
    chips.replaceChildren(...(state.skipped.length ? state.skipped.map((name, i) =>
      el("span", {class: "chip"}, name, el("button", {"aria-label": "إزالة", onclick: () => { state.skipped.splice(i, 1); drawChips(); }}, "✕")))
      : [el("span", {class: "muted"}, "لا توجد مباني متخطاة")]));
  }
  drawChips();
  function add() { const v = addInput.value.trim(); if (v && !state.skipped.includes(v)) { state.skipped.push(v); drawChips(); } addInput.value = ""; }
  return el("section", {class: "card"}, el("h2", {}, "اعدادات الخريطة"),
    el("div", {class: "stats"},
      BUILDINGS.map(([k, label]) => el("div", {class: "stat"}, el("span", {class: "muted"}, label), el("b", {}, counts[k] || 0))),
      el("div", {class: "stat"}, el("span", {class: "muted"}, "نقاط القوة المكتسبة"), el("b", {}, ms.gained_power || 0)),
      el("div", {class: "stat"}, el("span", {class: "muted"}, "التحدي الناري"), el("b", {}, ms.hell_event_points || 0))),
    el("h2", {style: "margin-top:14px"}, "تخطى"), chips,
    el("div", {class: "inline"}, addInput, el("button", {class: "btn ghost", onclick: add}, "إضافة")),
    el("button", {class: "btn", style: "margin-top:12px;width:100%", onclick: () => act(async () => {
      add(); await api("/api/castle/" + c.id + "/map", "POST", {skipped_buildings: state.skipped}); toast("تم الحفظ ✅"); await load(); })}, "حفظ"));
}

function questCard(c) {
  const qs = c.quest_settings, boxes = {};
  const rows = QUESTS.map(([k, label]) => { boxes[k] = el("input", {type: "checkbox", class: "sw", checked: !!qs[k]});
    return el("label", {class: "row"}, el("span", {}, label), boxes[k]); });
  boxes.use_all_free_wishes = el("input", {type: "checkbox", class: "sw", checked: !!qs.use_all_free_wishes});
  const wish = el("select", {}, WISH_TYPES.map(t => el("option", {value: t}, t))); wish.value = qs.wish_type || "القمح";
  return el("section", {class: "card"}, el("h2", {}, "اعدادات المهام — المهام اليومية"), rows,
    el("label", {class: "row"}, el("span", {}, "استخدام جميع الأمنيات المجانية"), boxes.use_all_free_wishes),
    el("div", {class: "row"}, el("span", {}, "نوع الأمنية"), el("div", {style: "min-width:130px"}, wish)),
    el("button", {class: "btn", style: "margin-top:12px;width:100%", onclick: () => act(async () => {
      const body = {}; for (const k in boxes) body[k] = boxes[k].checked; body.wish_type = wish.value;
      await api("/api/castle/" + c.id + "/quests", "POST", body); toast("تم الحفظ ✅"); await load(); })}, "حفظ"));
}

act(load);
</script>
</body>
</html>
"""


@app.get("/")
def index():
    return Response(INDEX_HTML, mimetype="text/html")


def start_web_server():
    port = CFG["port"]

    def _serve():
        try:
            from waitress import serve
            serve(app, host="0.0.0.0", port=port, threads=8)
        except ImportError:
            log.warning("waitress is not installed - falling back to the Flask development server")
            app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)

    thread = threading.Thread(target=_serve, name="web", daemon=True)
    thread.start()
    log.info("WebApp listening on 0.0.0.0:%s  (health: /health)", port)


# ==========================================================================
# 9. SELF-CHECK + MAIN
# ==========================================================================
def selftest():
    """python main.py --check : validates flows, template matching and the database logic."""
    import tempfile
    problems = []
    names = set()

    def collect(steps):
        for st in steps:
            for key in ("tap", "scroll_find"):
                if key in st:
                    names.add(st[key])
            for branch in ("then", "else"):
                if branch in st:
                    collect(st[branch])

    for flow in get_flows().values():
        collect(flow["steps"])
    for name in sorted(names):
        variants = [name.format_map(_Ctx({"wish_type": w})) for w in WISH_TYPES.values()] if "{" in name else [name]
        for v in variants:
            if v not in PRESETS:
                problems.append(f"flow uses unknown template '{v}'")
    for _k, tab, _s, _l in MAP_TARGETS:
        if tab not in PRESETS:
            problems.append(f"map tab '{tab}' missing from presets")

    with tempfile.TemporaryDirectory() as tmp:
        ensure_templates(os.path.join(tmp, "t"))
        tpl = imread_unicode(os.path.join(tmp, "t", "search_btn.png"))
        rng = np.random.default_rng(1)
        screen = rng.integers(0, 255, (1920, 1080, 3), dtype=np.uint8)
        h, w = tpl.shape[:2]
        screen[500:500 + h, 300:300 + w] = tpl
        tm = TemplateMatcher()
        tm.load = lambda n: tpl
        hit = tm.find(screen, "search_btn")
        if not hit or abs(hit[0] - (300 + w // 2)) > 2 or abs(hit[1] - (500 + h // 2)) > 2:
            problems.append("template matching did not find the pasted template")
        if tm.find(screen[:10, :10], "search_btn") is not None:
            problems.append("oversized template must be rejected safely")
        if tm.find(None, "search_btn") is not None:
            problems.append("None screen must be rejected safely")

        global DB_PATH
        old = DB_PATH
        legacy = os.path.join(tmp, "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.execute("CREATE TABLE castles (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, "
                     "castle_name TEXT NOT NULL, igg_id TEXT NOT NULL UNIQUE, expires_at TEXT, "
                     "is_running INTEGER NOT NULL DEFAULT 0, quest_settings_json TEXT, map_settings_json TEXT)")
        conn.commit()
        conn.close()
        DB_PATH = legacy
        init_db()
        with connect() as c:
            if "device_serial" not in [r["name"] for r in c.execute("PRAGMA table_info(castles)")]:
                problems.append("database migration did not add device_serial")
        DB_PATH = os.path.join(tmp, "test.db")
        try:
            init_db()
            code = db_create_code("قلعة الاختبار", "999001", 2)
            ok, msg, cid = db_redeem_code(111, code)
            if not ok:
                problems.append("redeem failed: " + msg)
            else:
                castle = db_get_castle(cid)
                if subscription_info(castle)["state"] != "soon":
                    problems.append("2-day subscription should be 'soon'")
                if db_redeem_code(111, code)[0]:
                    problems.append("code was accepted twice")
                if db_redeem_code(222, db_create_code("x", "999001", 5))[0]:
                    problems.append("castle owned by another user was redeemed")
                db_bump_stats(cid, "farm", 100, 5)
                if db_get_castle(cid)["map_settings"]["building_counts"]["farm"] != 1:
                    problems.append("stats bump failed")
        finally:
            DB_PATH = old

    if problems:
        print("CHECK FAILED:")
        for p in problems:
            print("  -", p)
        return 1
    print("CHECK OK: flows, template matching and database logic all passed.")
    return 0


def main():
    if "--check" in sys.argv:
        sys.exit(selftest())
    if not CFG["telegram_token"]:
        print("\n[x] TELEGRAM_TOKEN is not set.\n"
              "    Put it in the TELEGRAM_TOKEN environment variable or in config.json (\"telegram_token\").\n")
        sys.exit(1)
    created = ensure_templates()
    if created:
        log.warning("%d placeholder templates were generated - crop real ones with crop_templates.py", len(created))
    init_db()
    if not CFG["admin_ids"] and not CFG["allowed_user_ids"]:
        log.warning("admin_ids and allowed_user_ids are empty - nobody can use the bot. Set them first.")
    start_web_server()
    try:
        ready = [d for d, st in list_devices() if st == "device"]
        ok = bool(ready)
        log.info("ADB devices ready: %s", ", ".join(ready) if ready else "none - will be checked when a session starts")
    except AdbError as exc:
        ok = False
        log.info("ADB not available yet: %s", exc)
    try:
        bot.remove_webhook()
    except Exception as exc:
        log.warning("remove_webhook failed: %s", exc)
    try:
        bot.set_my_commands([types.BotCommand(c, d) for c, d in [
            ("start", "بدء"), ("panel", "لوحة التحكم"), ("run", "بدء التشغيل"), ("stop", "إيقاف التشغيل"),
            ("shot", "لقطة مباشرة"), ("status", "الحالة"), ("devices", "الأجهزة"),
            ("redeem", "تفعيل كود"), ("newcode", "إنشاء كود (مشرف)"), ("setdevice", "ربط قلعة بجهاز (مشرف)")]])
    except Exception as exc:
        log.warning("set_my_commands failed: %s", exc)
    if CFG["notify_chat_id"]:
        send_safe(CFG["notify_chat_id"], "🟢 البوت يعمل الآن" + ("" if ok else "\n⚠️ الجهاز غير متصل عبر ADB حاليًا."))
    log.info("Telegram polling started")
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)


if __name__ == "__main__":
    main()
