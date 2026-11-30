from __future__ import annotations

import asyncio
import html
import logging
import os
import random
import re
import secrets
import sqlite3
import string
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    TelegramObject,
)

# ================= الإعدادات =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9241681663:AAGewOZ0iVaZ78eAawyWlLYCMM7UHP7WWnA").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "8704088385").strip())
DB_PATH = os.getenv("DB_PATH", "nova_store_v3.db").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("NOVA_STORE")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def format_user_mention(user_id: int, full_name: Optional[str] = None, username: Optional[str] = None) -> str:
    clean_name = html.escape((full_name or "مستخدم").strip() or "مستخدم")
    clean_u = (username or "").strip().lstrip("@")
    if clean_u:
        return f"<b>{clean_name}</b> (@{html.escape(clean_u)}) — <code>{user_id}</code>"
    return f"<b>{clean_name}</b> — <code>{user_id}</code>"


def parse_chat_target(raw: str) -> int | str:
    s = raw.strip()
    if s.startswith(("https://t.me/", "http://t.me/", "t.me/")):
        slug = re.sub(r"^(?:https?://)?t\.me/", "", s, flags=re.IGNORECASE).split("?")[0].strip("/")
        if slug.startswith("+") or slug.lower().startswith("joinchat/"):
            return s
        if slug.lower().startswith("c/"):
            parts = slug.split("/")
            if len(parts) >= 2 and parts[1].isdigit():
                return int(f"-100{parts[1]}")
        return f"@{slug}" if slug else s
    if s.lstrip("-").isdigit():
        return int(s)
    return s if s.startswith("@") else f"@{s}"


def build_channel_link(raw_input: str, chat_obj: Any, chat_id_str: str) -> str:
    s = raw_input.strip()
    if getattr(chat_obj, "invite_link", None):
        return str(chat_obj.invite_link)
    if getattr(chat_obj, "username", None):
        return f"https://t.me/{chat_obj.username}"
    if s.startswith(("https://t.me/", "http://t.me/")):
        return s
    if s.lower().startswith("t.me/"):
        return f"https://{s}"
    if s.startswith("@") and len(s) > 1:
        return f"https://t.me/{s.lstrip('@')}"
    if chat_id_str.startswith("-100"):
        return f"https://t.me/c/{chat_id_str[4:]}"
    return s


async def resolve_channel_info(bot: Bot, raw_input: str) -> dict[str, Any]:
    target = parse_chat_target(raw_input)
    chat_obj = None
    try:
        chat_obj = await bot.get_chat(target)
    except Exception:
        if isinstance(target, str) and target.startswith("@"):
            try:
                chat_obj = await bot.get_chat(target.lstrip("@"))
            except Exception:
                chat_obj = None

    if chat_obj:
        resolved_id = str(chat_obj.id)
        title = str(
            getattr(chat_obj, "title", None)
            or getattr(chat_obj, "full_name", None)
            or raw_input.strip()
        )
    else:
        resolved_id = str(target)
        clean_title = raw_input.strip().rstrip("/")
        if "/" in clean_title:
            clean_title = clean_title.split("/")[-1]
        title = clean_title.lstrip("@") or "قناة"

    invite_link = build_channel_link(raw_input, chat_obj, resolved_id)

    bot_is_admin = False
    bot_status = "unknown"
    try:
        me = await bot.get_me()
        lookup_target: int | str = int(resolved_id) if resolved_id.lstrip("-").isdigit() else resolved_id
        member = await bot.get_chat_member(lookup_target, me.id)
        bot_status = str(getattr(member, "status", "unknown"))
        bot_is_admin = bot_status in ("administrator", "creator")
    except Exception:
        bot_is_admin = False

    return {
        "chat_id": resolved_id,
        "title": title,
        "invite_link": invite_link,
        "bot_is_admin": bot_is_admin,
        "bot_status": bot_status,
        "found": chat_obj is not None,
    }


def generate_random_code(length: int = 8) -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "NOVA-" + "".join(secrets.choice(alphabet) for _ in range(length))


# ================= قاعدة البيانات (SQLite آمنة) =================
class Database:
    def __init__(self, path: str, owner_id: int) -> None:
        self.path = path
        self.owner_id = owner_id
        self._lock = asyncio.Lock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_sync(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    full_name TEXT NOT NULL DEFAULT '',
                    points INTEGER NOT NULL DEFAULT 0 CHECK (points >= 0),
                    total_earned INTEGER NOT NULL DEFAULT 0 CHECK (total_earned >= 0),
                    total_spent INTEGER NOT NULL DEFAULT 0 CHECK (total_spent >= 0),
                    referrer_id INTEGER,
                    is_verified INTEGER NOT NULL DEFAULT 0,
                    captcha_fails INTEGER NOT NULL DEFAULT 0,
                    captcha_ban_until TEXT,
                    is_banned INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_active TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS products (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    photo_file_id TEXT,
                    price_points INTEGER NOT NULL CHECK (price_points > 0),
                    delivery_type TEXT NOT NULL DEFAULT 'manual',
                    contact_username TEXT,
                    is_featured INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    sold_count INTEGER NOT NULL DEFAULT 0 CHECK (sold_count >= 0),
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    product_id INTEGER,
                    product_name TEXT NOT NULL,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    total_points INTEGER NOT NULL,
                    delivery_type TEXT NOT NULL DEFAULT 'manual',
                    contact_username TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    rating INTEGER,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    tx_type TEXT NOT NULL,
                    points INTEGER NOT NULL,
                    description TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS referrals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    referrer_id INTEGER NOT NULL,
                    referred_id INTEGER NOT NULL UNIQUE,
                    reward_points INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    invite_link TEXT NOT NULL,
                    reward_points INTEGER NOT NULL CHECK (reward_points > 0),
                    max_completions INTEGER NOT NULL DEFAULT 100,
                    completions_count INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS task_completions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    reward_points INTEGER NOT NULL,
                    completed_at TEXT NOT NULL,
                    UNIQUE(task_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS promo_codes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    points INTEGER NOT NULL CHECK (points > 0),
                    max_uses INTEGER NOT NULL CHECK (max_uses > 0),
                    used_count INTEGER NOT NULL DEFAULT 0,
                    expires_at TEXT,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS promo_redemptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    promo_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    points INTEGER NOT NULL,
                    redeemed_at TEXT NOT NULL,
                    UNIQUE(promo_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS force_sub_channels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    invite_link TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ad_channels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    invite_link TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS member_listings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    seller_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    photo_file_id TEXT,
                    price_text TEXT NOT NULL,
                    contact_info TEXT NOT NULL DEFAULT '',
                    fee_paid INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS admins (
                    user_id INTEGER PRIMARY KEY,
                    role_title TEXT NOT NULL DEFAULT 'مشرف',
                    can_manage_store INTEGER NOT NULL DEFAULT 0,
                    can_manage_users INTEGER NOT NULL DEFAULT 0,
                    can_manage_marketing INTEGER NOT NULL DEFAULT 0,
                    can_manage_system INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bot_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

            cols = {r["name"] for r in conn.execute("PRAGMA table_info(member_listings)").fetchall()}
            if cols and "price_text" not in cols:
                conn.execute("ALTER TABLE member_listings ADD COLUMN price_text TEXT NOT NULL DEFAULT ''")
            if cols and "contact_info" not in cols:
                conn.execute("ALTER TABLE member_listings ADD COLUMN contact_info TEXT NOT NULL DEFAULT ''")

            defaults = {
                "referral_reward": "1",
                "member_market_list_fee": "0",
                "member_market_buy_fee": "3",
                "ad_channel_id": "",
                "ad_channel_enabled": "0",
                "support_username": "",
                "maintenance_mode": "0",
                "points_buy_contact": "",
                "google_play_points": "100",
                "google_play_price": "1$",
                "google_play_link": "",
                "flexy_points": "100",
                "flexy_price": "200 دج",
                "paypal_points": "100",
                "paypal_price": "1$",
                "binance_points": "100",
                "binance_price": "1 USDT",
                "stars_points": "100",
                "stars_price": "50 نجمة",
            }
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO bot_settings (key, value) VALUES (?, ?)",
                    (k, v),
                )

            old_ad_id = conn.execute("SELECT value FROM bot_settings WHERE key = 'ad_channel_id'").fetchone()
            old_ad_en = conn.execute("SELECT value FROM bot_settings WHERE key = 'ad_channel_enabled'").fetchone()
            if old_ad_id and str(old_ad_id["value"]).strip():
                ch_val = str(old_ad_id["value"]).strip()
                en_val = 1 if (old_ad_en and str(old_ad_en["value"]).strip() == "1") else 0
                conn.execute(
                    "INSERT OR IGNORE INTO ad_channels (chat_id, title, invite_link, is_active, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (ch_val, ch_val, build_channel_link(ch_val, None, ch_val), en_val, utc_now()),
                )

            conn.commit()
        finally:
            conn.close()

    async def init(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._init_sync)

    async def fetch_all(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        def _run() -> list[dict[str, Any]]:
            conn = self._connect()
            try:
                return [dict(r) for r in conn.execute(query, params).fetchall()]
            finally:
                conn.close()

        return await asyncio.to_thread(_run)

    async def fetch_one(self, query: str, params: tuple[Any, ...] = ()) -> Optional[dict[str, Any]]:
        rows = await self.fetch_all(query, params)
        return rows[0] if rows else None

    async def execute_write(self, query: str, params: tuple[Any, ...] = ()) -> int:
        def _run() -> int:
            conn = self._connect()
            try:
                cur = conn.execute(query, params)
                conn.commit()
                return int(cur.lastrowid or 0)
            finally:
                conn.close()

        async with self._lock:
            return await asyncio.to_thread(_run)

    async def get_setting(self, key: str, default: str = "") -> str:
        row = await self.fetch_one("SELECT value FROM bot_settings WHERE key = ?", (key,))
        return str(row["value"]) if row else default

    async def set_setting(self, key: str, value: str) -> None:
        await self.execute_write(
            "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    async def upsert_user(
        self,
        user_id: int,
        username: Optional[str],
        full_name: str,
        referrer_id: Optional[int] = None,
    ) -> tuple[dict[str, Any], bool]:
        def _run() -> tuple[dict[str, Any], bool]:
            now = utc_now()
            clean_u = username.lstrip("@") if username else None
            clean_n = full_name.strip() if full_name else "مستخدم"
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE users SET username = ?, full_name = ?, last_active = ? WHERE user_id = ?",
                        (clean_u, clean_n, now, user_id),
                    )
                    conn.commit()
                    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                    return dict(row), False

                valid_ref: Optional[int] = None
                if referrer_id and referrer_id != user_id:
                    r_row = conn.execute(
                        "SELECT user_id, is_banned FROM users WHERE user_id = ?",
                        (referrer_id,),
                    ).fetchone()
                    if r_row and not r_row["is_banned"]:
                        valid_ref = int(referrer_id)

                conn.execute(
                    """
                    INSERT INTO users (
                        user_id, username, full_name, points, total_earned, total_spent,
                        referrer_id, is_verified, captcha_fails, captcha_ban_until,
                        is_banned, created_at, last_active
                    )
                    VALUES (?, ?, ?, 0, 0, 0, ?, 0, 0, NULL, 0, ?, ?)
                    """,
                    (user_id, clean_u, clean_n, valid_ref, now, now),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                return dict(row), True
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        async with self._lock:
            return await asyncio.to_thread(_run)

    async def record_captcha(self, user_id: int, passed: bool, max_fails: int = 3, ban_mins: int = 15) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            now_dt = datetime.now(timezone.utc)
            now_iso = now_dt.isoformat()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                u = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                if not u:
                    conn.rollback()
                    return {"ok": False}
                if passed:
                    conn.execute(
                        "UPDATE users SET is_verified = 1, captcha_fails = 0, captcha_ban_until = NULL, last_active = ? WHERE user_id = ?",
                        (now_iso, user_id),
                    )
                    conn.commit()
                    return {"ok": True, "passed": True}

                fails = int(u["captcha_fails"]) + 1
                if fails >= max_fails:
                    ban_until = (now_dt + timedelta(minutes=ban_mins)).isoformat()
                    conn.execute(
                        "UPDATE users SET captcha_fails = 0, captcha_ban_until = ?, last_active = ? WHERE user_id = ?",
                        (ban_until, now_iso, user_id),
                    )
                    conn.commit()
                    return {"ok": True, "passed": False, "temp_banned": True, "minutes": ban_mins}

                conn.execute(
                    "UPDATE users SET captcha_fails = ?, last_active = ? WHERE user_id = ?",
                    (fails, now_iso, user_id),
                )
                conn.commit()
                return {"ok": True, "passed": False, "temp_banned": False, "remaining": max_fails - fails}
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        async with self._lock:
            return await asyncio.to_thread(_run)

    async def claim_referral(self, referred_id: int) -> Optional[dict[str, Any]]:
        def _run() -> Optional[dict[str, Any]]:
            now = utc_now()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                u = conn.execute("SELECT * FROM users WHERE user_id = ?", (referred_id,)).fetchone()
                if not u or not u["is_verified"] or u["is_banned"] or not u["referrer_id"]:
                    conn.rollback()
                    return None
                ref_id = int(u["referrer_id"])
                if ref_id == referred_id:
                    conn.rollback()
                    return None
                ref_user = conn.execute("SELECT user_id, is_banned FROM users WHERE user_id = ?", (ref_id,)).fetchone()
                if not ref_user or ref_user["is_banned"]:
                    conn.rollback()
                    return None
                if conn.execute("SELECT id FROM referrals WHERE referred_id = ?", (referred_id,)).fetchone():
                    conn.rollback()
                    return None

                s_row = conn.execute("SELECT value FROM bot_settings WHERE key = 'referral_reward'").fetchone()
                reward = int(s_row["value"]) if s_row and int(s_row["value"]) >= 0 else 1

                conn.execute(
                    "INSERT INTO referrals (referrer_id, referred_id, reward_points, created_at) VALUES (?, ?, ?, ?)",
                    (ref_id, referred_id, reward, now),
                )
                if reward > 0:
                    conn.execute(
                        "UPDATE users SET points = points + ?, total_earned = total_earned + ? WHERE user_id = ?",
                        (reward, reward, ref_id),
                    )
                    conn.execute(
                        "INSERT INTO transactions (user_id, tx_type, points, description, created_at) VALUES (?, 'referral', ?, ?, ?)",
                        (ref_id, reward, f"مكافأة إحالة المستخدم #{referred_id}", now),
                    )
                conn.commit()
                return {"referrer_id": ref_id, "referred_id": referred_id, "reward": reward}
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        async with self._lock:
            return await asyncio.to_thread(_run)

    async def adjust_points(self, user_id: int, delta: int, tx_type: str, description: str) -> tuple[bool, str]:
        def _run() -> tuple[bool, str]:
            if delta == 0:
                return True, "تمت العملية بدون خصم نقاط."
            now = utc_now()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                u = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                if not u:
                    conn.rollback()
                    return False, "المستخدم غير موجود."
                if delta < 0 and int(u["points"]) + delta < 0:
                    conn.rollback()
                    return False, f"رصيدك ({u['points']} نقطة) غير كافٍ. المطلوب: {abs(delta)} نقطة."
                earned = delta if delta > 0 else 0
                spent = abs(delta) if delta < 0 else 0
                conn.execute(
                    "UPDATE users SET points = points + ?, total_earned = total_earned + ?, total_spent = total_spent + ? WHERE user_id = ?",
                    (delta, earned, spent, user_id),
                )
                conn.execute(
                    "INSERT INTO transactions (user_id, tx_type, points, description, created_at) VALUES (?, ?, ?, ?, ?)",
                    (user_id, tx_type, delta, description, now),
                )
                conn.commit()
                return True, "تم تحديث الرصيد بنجاح."
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        async with self._lock:
            return await asyncio.to_thread(_run)

    async def execute_purchase(
        self,
        user_id: int,
        product_id: int,
        qty: int = 1,
        username: Optional[str] = None,
        full_name: str = "مستخدم",
    ) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            now = utc_now()
            actual_qty = max(1, int(qty))
            clean_u = username.lstrip("@") if username else None
            clean_n = full_name.strip() if full_name else "مستخدم"
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    INSERT INTO users (
                        user_id, username, full_name, points, total_earned, total_spent,
                        referrer_id, is_verified, captcha_fails, captcha_ban_until,
                        is_banned, created_at, last_active
                    )
                    VALUES (?, ?, ?, 0, 0, 0, NULL, 1, 0, NULL, 0, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, users.username),
                        full_name = CASE WHEN excluded.full_name != '' THEN excluded.full_name ELSE users.full_name END,
                        last_active = excluded.last_active
                    """,
                    (user_id, clean_u, clean_n, now, now),
                )
                u = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                if not u or u["is_banned"]:
                    conn.rollback()
                    return {"ok": False, "error": "الحساب غير متاح."}
                p = conn.execute("SELECT * FROM products WHERE id = ? AND is_active = 1", (product_id,)).fetchone()
                if not p:
                    conn.rollback()
                    return {"ok": False, "error": "المنتج غير متاح."}

                cost = int(p["price_points"]) * actual_qty
                if int(u["points"]) < cost:
                    conn.rollback()
                    return {"ok": False, "error": f"رصيدك ({u['points']}) أقل من المطلوب ({cost})."}

                conn.execute(
                    "UPDATE users SET points = points - ?, total_spent = total_spent + ? WHERE user_id = ?",
                    (cost, cost, user_id),
                )
                conn.execute(
                    "UPDATE products SET sold_count = sold_count + ? WHERE id = ?",
                    (actual_qty, product_id),
                )
                cur = conn.execute(
                    """
                    INSERT INTO orders (
                        user_id, product_id, product_name, quantity, total_points,
                        delivery_type, contact_username, status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'manual', ?, 'pending', ?)
                    """,
                    (
                        user_id,
                        product_id,
                        str(p["name"]),
                        actual_qty,
                        cost,
                        p["contact_username"],
                        now,
                    ),
                )
                oid = int(cur.lastrowid)
                conn.execute(
                    "INSERT INTO transactions (user_id, tx_type, points, description, created_at) VALUES (?, 'purchase', ?, ?, ?)",
                    (user_id, -cost, f"شراء #{oid}: {p['name']} (x{actual_qty})", now),
                )
                conn.commit()
                return {
                    "ok": True,
                    "order_id": oid,
                    "product_id": product_id,
                    "product_name": str(p["name"]),
                    "quantity": actual_qty,
                    "total_points": cost,
                    "delivery_type": "manual",
                    "contact_username": p["contact_username"],
                    "remaining_points": int(u["points"]) - cost,
                    "buyer_name": str(u["full_name"]),
                    "buyer_username": u["username"],
                }
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        async with self._lock:
            return await asyncio.to_thread(_run)

    async def set_order_status(self, order_id: int, new_status: str) -> tuple[bool, str]:
        def _run() -> tuple[bool, str]:
            if new_status not in ("completed", "cancelled"):
                return False, "حالة غير صالحة."
            now = utc_now()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                o = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
                if not o:
                    conn.rollback()
                    return False, "الطلب غير موجود."
                prev = str(o["status"])
                if prev == new_status:
                    conn.rollback()
                    return False, f"الطلب بالفعل بحالة {new_status}."
                if new_status == "cancelled" and prev != "cancelled":
                    refund = int(o["total_points"])
                    uid = int(o["user_id"])
                    conn.execute(
                        "UPDATE users SET points = points + ?, total_spent = MAX(0, total_spent - ?) WHERE user_id = ?",
                        (refund, refund, uid),
                    )
                    conn.execute(
                        "INSERT INTO transactions (user_id, tx_type, points, description, created_at) VALUES (?, 'refund', ?, ?, ?)",
                        (uid, refund, f"استرجاع نقاط الطلب الملغي #{order_id}", now),
                    )
                    if o["product_id"]:
                        conn.execute(
                            "UPDATE products SET sold_count = MAX(0, sold_count - ?) WHERE id = ?",
                            (int(o["quantity"]), int(o["product_id"])),
                        )
                conn.execute("UPDATE orders SET status = ? WHERE id = ?", (new_status, order_id))
                conn.commit()
                return True, f"تم تحديث الطلب #{order_id} إلى {new_status}."
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        async with self._lock:
            return await asyncio.to_thread(_run)

    async def get_admin_perms(self, user_id: int) -> Optional[dict[str, bool]]:
        if int(user_id) == int(self.owner_id):
            return {
                "is_owner": True,
                "can_manage_store": True,
                "can_manage_users": True,
                "can_manage_marketing": True,
                "can_manage_system": True,
            }
        return None

    async def get_stats(self) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            last_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
            conn = self._connect()
            try:
                total_users = int(conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"])
                new_users = int(conn.execute("SELECT COUNT(*) AS c FROM users WHERE created_at >= ?", (last_24h,)).fetchone()["c"])
                active_users = int(conn.execute("SELECT COUNT(*) AS c FROM users WHERE last_active >= ?", (last_24h,)).fetchone()["c"])
                total_products = int(conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"])
                total_orders = int(conn.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"])
                completed_orders = int(conn.execute("SELECT COUNT(*) AS c FROM orders WHERE status = 'completed'").fetchone()["c"])
                cancelled_orders = int(conn.execute("SELECT COUNT(*) AS c FROM orders WHERE status = 'cancelled'").fetchone()["c"])
                earned = int(conn.execute("SELECT COALESCE(SUM(total_earned), 0) AS s FROM users").fetchone()["s"])
                spent = int(conn.execute("SELECT COALESCE(SUM(total_spent), 0) AS s FROM users").fetchone()["s"])
                refs = int(conn.execute("SELECT COUNT(*) AS c FROM referrals").fetchone()["c"])
                promos = int(conn.execute("SELECT COALESCE(SUM(used_count), 0) AS s FROM promo_codes").fetchone()["s"])
                top = [
                    dict(r)
                    for r in conn.execute("SELECT name, sold_count FROM products ORDER BY sold_count DESC LIMIT 5").fetchall()
                ]
                return {
                    "total_users": total_users,
                    "new_users": new_users,
                    "active_users": active_users,
                    "total_products": total_products,
                    "total_orders": total_orders,
                    "completed_orders": completed_orders,
                    "cancelled_orders": cancelled_orders,
                    "earned": earned,
                    "spent": spent,
                    "refs": refs,
                    "promos": promos,
                    "top": top,
                }
            finally:
                conn.close()

        return await asyncio.to_thread(_run)


db = Database(DB_PATH, OWNER_ID)


# ================= التحقق والاشتراك والإعلانات =================
FRUITS = [
    ("التفاحة", "🍎"),
    ("الموزة", "🍌"),
    ("البرتقالة", "🍊"),
    ("الفراولة", "🍓"),
    ("البطيخة", "🍉"),
    ("العنب", "🍇"),
]


async def send_captcha(msg: Message, user_id: int, edit: bool = False) -> None:
    target_name, target_emoji = random.choice(FRUITS)
    others = [x for x in FRUITS if x[0] != target_name]
    opts = random.sample(others, k=3) + [(target_name, target_emoji)]
    random.shuffle(opts)

    rows: list[list[InlineKeyboardButton]] = []
    cur: list[InlineKeyboardButton] = []
    for name, emoji in opts:
        ok = 1 if name == target_name else 0
        cur.append(InlineKeyboardButton(text=f"{emoji} {name}", callback_data=f"cap:{user_id}:{ok}"))
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    if cur:
        rows.append(cur)

    txt = (
        "🛡️ <b>اختبار التحقق البشري (CAPTCHA)</b>\n\n"
        f"اختر <b>{html.escape(target_emoji)} {html.escape(target_name)}</b> للمتابعة إلى <b>NOVA STORE</b>:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    if edit:
        try:
            await msg.edit_text(txt, reply_markup=kb, parse_mode=ParseMode.HTML)
            return
        except Exception:
            pass
    await msg.answer(txt, reply_markup=kb, parse_mode=ParseMode.HTML)


async def check_fsub(bot: Bot, user_id: int, ev: Message | CallbackQuery) -> bool:
    if int(user_id) == int(OWNER_ID):
        return True
    chs = await db.fetch_all("SELECT * FROM force_sub_channels WHERE is_active = 1 ORDER BY id ASC")
    if not chs:
        return True

    missing: list[dict[str, Any]] = []
    for ch in chs:
        target = parse_chat_target(str(ch["chat_id"]))
        try:
            m = await bot.get_chat_member(target, user_id)
            if str(getattr(m, "status", "")) in ("left", "kicked", "restricted") and not getattr(m, "is_member", False):
                missing.append(ch)
            elif str(getattr(m, "status", "")) in ("left", "kicked"):
                missing.append(ch)
        except Exception:
            missing.append(ch)

    if not missing:
        return True

    rows: list[list[InlineKeyboardButton]] = []
    for c in missing:
        link = str(c.get("invite_link") or "").strip()
        if link.startswith(("https://t.me/", "http://t.me/")):
            rows.append([InlineKeyboardButton(text=f"🟩 اشتراك في {c['title']}", url=link)])
    rows.append([InlineKeyboardButton(text="🟦 تحقق من الاشتراك", callback_data="check_fsub")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    txt = "🔒 <b>يجب الاشتراك في قنوات ومجموعات الاشتراك الإجباري أولاً لاستخدام البوت:</b>"
    if isinstance(ev, Message):
        await ev.answer(txt, reply_markup=kb, parse_mode=ParseMode.HTML)
    elif isinstance(ev, CallbackQuery):
        if ev.message:
            await ev.message.answer(txt, reply_markup=kb, parse_mode=ParseMode.HTML)
        await ev.answer("يجب الاشتراك في القنوات المطلوبة أولاً.", show_alert=True)
    return False


async def broadcast_to_ad_channels(
    bot: Bot,
    text: str,
    photo_file_id: Optional[str] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> dict[str, Any]:
    chs = await db.fetch_all("SELECT * FROM ad_channels WHERE is_active = 1 ORDER BY id ASC")
    if not chs:
        return {"total": 0, "ok": 0, "failed": [], "no_active": True}

    ok_count = 0
    failed: list[str] = []

    for ch in chs:
        raw_id = str(ch["chat_id"])
        target = parse_chat_target(raw_id)
        sent = False
        last_err = ""

        attempts = [
            (photo_file_id, reply_markup),
            (photo_file_id, None),
            (None, reply_markup),
            (None, None),
        ]
        seen_attempts: set[tuple[Optional[str], bool]] = set()

        for p_id, kb in attempts:
            sig = (p_id, kb is not None)
            if sig in seen_attempts:
                continue
            seen_attempts.add(sig)
            try:
                if p_id:
                    await bot.send_photo(
                        target,
                        p_id,
                        caption=text,
                        reply_markup=kb,
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await bot.send_message(
                        target,
                        text,
                        reply_markup=kb,
                        parse_mode=ParseMode.HTML,
                    )
                sent = True
                break
            except Exception as e:
                last_err = str(e)

        if sent:
            ok_count += 1
        else:
            logger.warning("فشل النشر في قناة الإعلانات %s: %s", ch["chat_id"], last_err)
            failed.append(f"{ch.get('title') or raw_id} ({last_err})")

    return {"total": len(chs), "ok": ok_count, "failed": failed, "no_active": False}


async def publish_new_product_ad(bot: Bot, product_id: int) -> dict[str, Any]:
    p = await db.fetch_one("SELECT * FROM products WHERE id = ? AND is_active = 1", (product_id,))
    if not p:
        return {"total": 0, "ok": 0, "failed": [], "no_active": True}
    me = await bot.get_me()
    deep_link = f"https://t.me/{me.username}?start=prod_{product_id}" if me.username else None
    kb = (
        InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🛒 شراء الآن", url=deep_link)]])
        if deep_link
        else None
    )
    txt = (
        "🔥 <b>تمت إضافة منتج جديد!</b>\n\n"
        f"📦 <b>اسم المنتج:</b> {html.escape(str(p['name']))}\n"
        f"📝 <b>وصف المنتج:</b> {html.escape(str(p['description'] or '-'))}\n"
        f"💰 <b>السعر بالنقاط:</b> <code>{p['price_points']}</code> نقطة"
    )
    return await broadcast_to_ad_channels(bot, txt, photo_file_id=p.get("photo_file_id"), reply_markup=kb)


async def publish_market_listing_ad(bot: Bot, listing_id: int) -> None:
    it = await db.fetch_one("SELECT * FROM member_listings WHERE id = ? AND status = 'approved'", (listing_id,))
    if not it:
        return
    seller_id = int(it["seller_id"])
    seller = await db.fetch_one("SELECT username, full_name FROM users WHERE user_id = ?", (seller_id,))
    seller_u = f"@{html.escape(str(seller['username']))}" if (seller and seller.get("username")) else f"<code>{seller_id}</code>"
    seller_name = html.escape(str(seller["full_name"])) if (seller and seller.get("full_name")) else "عضو"
    price_disp = html.escape(str(it.get("price_text") or "حسب الاتفاق"))
    _, buy_fee = await get_market_fees()

    me = await bot.get_me()
    deep_link = f"https://t.me/{me.username}?start=mkt_{listing_id}" if me.username else None
    kb = (
        InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🛒 عرض التفاصيل والشراء", url=deep_link)]]
        )
        if deep_link
        else None
    )
    txt = (
        "🏪 <b>عرض جديد في سوق الأعضاء!</b>\n\n"
        f"📦 <b>السلعة / العرض:</b> {html.escape(str(it['title']))}\n"
        f"📝 <b>الوصف:</b> {html.escape(str(it['description'] or '-'))}\n"
        f"💵 <b>السعر المطلوب:</b> <b>{price_disp}</b>\n"
        f"💳 <b>رسوم طلب الشراء:</b> <code>{buy_fee}</code> نقطة\n"
        f"👤 <b>البائع:</b> {seller_name} ({seller_u})"
    )
    await broadcast_to_ad_channels(bot, txt, photo_file_id=it.get("photo_file_id"), reply_markup=kb)


async def publish_purchase_ad(bot: Bot, res: dict[str, Any], buyer_id: int) -> None:
    buyer_name = html.escape(str(res.get("buyer_name") or "مستخدم"))
    buyer_u = f"@{html.escape(str(res['buyer_username']))}" if res.get("buyer_username") else f"<code>{buyer_id}</code>"
    prod_name = html.escape(str(res.get("product_name") or ""))
    qty = int(res.get("quantity") or 1)
    pts = int(res.get("total_points") or 0)
    oid = int(res.get("order_id") or 0)

    me = await bot.get_me()
    deep_link = f"https://t.me/{me.username}" if me.username else None
    kb = (
        InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🛒 دخول المتجر", url=deep_link)]])
        if deep_link
        else None
    )
    txt = (
        "🛍️ <b>عملية شراء جديدة في المتجر!</b>\n\n"
        f"👤 <b>المشتري:</b> {buyer_name} ({buyer_u})\n"
        f"📦 <b>المنتج:</b> {prod_name} (x{qty})\n"
        f"💰 <b>القيمة:</b> <code>{pts}</code> نقطة\n"
        f"🧾 <b>رقم الطلب:</b> <code>#{oid}</code>"
    )
    await broadcast_to_ad_channels(bot, txt, reply_markup=kb)


async def publish_rating_ad(bot: Bot, user_id: int, full_name: str, username: Optional[str], order_id: int, stars: int) -> None:
    order = await db.fetch_one("SELECT product_name, total_points FROM orders WHERE id = ?", (order_id,))
    prod_name = html.escape(str(order["product_name"])) if order else f"طلب #{order_id}"
    u_tag = f"@{html.escape(username)}" if username else f"<code>{user_id}</code>"
    stars_bar = "⭐" * max(1, min(5, stars))
    txt = (
        "🌟 <b>تقييم جديد من عميل!</b>\n\n"
        f"👤 <b>العميل:</b> {html.escape(full_name or 'مستخدم')} ({u_tag})\n"
        f"📦 <b>المنتج:</b> {prod_name}\n"
        f"📊 <b>التقييم:</b> {stars_bar} (<code>{stars}</code>/5)"
    )
    await broadcast_to_ad_channels(bot, txt)


# ================= Middleware =================
class GateMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: TelegramObject, data: dict[str, Any]):
        u = getattr(event, "from_user", None)
        if not u:
            return await handler(event, data)

        perms = await db.get_admin_perms(u.id)
        db_u, _ = await db.upsert_user(u.id, u.username, u.full_name)

        if await db.get_setting("maintenance_mode", "0") == "1" and int(u.id) != int(OWNER_ID):
            if isinstance(event, Message):
                await event.answer("🛠️ <b>البوت في وضع الصيانة حالياً، يرجى المحاولة لاحقاً.</b>", parse_mode=ParseMode.HTML)
            elif isinstance(event, CallbackQuery):
                if event.message:
                    try:
                        await event.message.answer("🛠️ <b>البوت في وضع الصيانة حالياً، يرجى المحاولة لاحقاً.</b>", parse_mode=ParseMode.HTML)
                    except Exception:
                        pass
                await event.answer("🛠️ البوت في وضع الصيانة حالياً.", show_alert=True)
            return None

        if db_u.get("is_banned") and u.id != OWNER_ID:
            if isinstance(event, Message):
                await event.answer("🚫 حسابك محظور من استخدام البوت.")
            elif isinstance(event, CallbackQuery):
                await event.answer("حسابك محظور.", show_alert=True)
            return None

        ban_str = db_u.get("captcha_ban_until")
        if ban_str and u.id != OWNER_ID:
            try:
                b_dt = datetime.fromisoformat(str(ban_str))
                if b_dt.tzinfo is None:
                    b_dt = b_dt.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) < b_dt:
                    mins = max(1, int((b_dt - datetime.now(timezone.utc)).total_seconds() + 59) // 60)
                    if isinstance(event, Message):
                        await event.answer(f"⏳ تم إيقافك مؤقتاً بسبب فشل التحقق. حاول بعد {mins} دقيقة.")
                    elif isinstance(event, CallbackQuery):
                        await event.answer(f"حاول بعد {mins} دقيقة.", show_alert=True)
                    return None
            except ValueError:
                pass

        bypass = (isinstance(event, Message) and (event.text or "").startswith("/start")) or (
            isinstance(event, CallbackQuery) and (event.data or "").startswith(("cap:", "check_fsub"))
        )
        if not db_u.get("is_verified") and u.id != OWNER_ID and not bypass:
            if isinstance(event, Message):
                await send_captcha(event, u.id, edit=False)
            elif isinstance(event, CallbackQuery) and event.message:
                await send_captcha(event.message, u.id, edit=True)
            return None

        data["perms"] = perms
        return await handler(event, data)


# ================= لوحات المفاتيح =================
def main_menu_kb(is_staff: bool) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="🛒 المتجر"), KeyboardButton(text="👤 حسابي")],
        [KeyboardButton(text="💰 محفظتي ورصيدي"), KeyboardButton(text="🎁 جمع النقاط")],
        [KeyboardButton(text="💎 شراء النقاط"), KeyboardButton(text="📦 طلباتي")],
        [KeyboardButton(text="🏪 سوق الأعضاء"), KeyboardButton(text="⭐ المنتجات المميزة")],
        [KeyboardButton(text="🎫 إدخال كود النقاط"), KeyboardButton(text="📞 التواصل مع الدعم")],
        [KeyboardButton(text="ℹ️ حول البوت")],
    ]
    if is_staff:
        rows.append([KeyboardButton(text="🛠️ لوحة التحكم")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def admin_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🟩 إضافة قسم", callback_data="adm:cat_add"),
                InlineKeyboardButton(text="🟦 إدارة الأقسام", callback_data="adm:cat_list"),
            ],
            [
                InlineKeyboardButton(text="🟩 إضافة منتج", callback_data="adm:prod_add"),
                InlineKeyboardButton(text="🟦 إدارة المنتجات", callback_data="adm:prod_list"),
            ],
            [
                InlineKeyboardButton(text="📋 الطلبات", callback_data="adm:orders"),
                InlineKeyboardButton(text="💎 إدارة النقاط وأسعارها", callback_data="adm:pts_cfg"),
            ],
            [
                InlineKeyboardButton(text="🎫 إنشاء كود نقاط", callback_data="adm:promo_add"),
                InlineKeyboardButton(text="🚫 حظر/فك حظر", callback_data="adm:ban"),
            ],
            [
                InlineKeyboardButton(text="🎁 إضافة مهمة تمويل", callback_data="adm:task_add"),
                InlineKeyboardButton(text="🔒 إدارة الاشتراك الإجباري", callback_data="adm:fsub_manage"),
            ],
            [
                InlineKeyboardButton(text="📣 إدارة قنوات الإعلانات", callback_data="adm:ad_manage"),
                InlineKeyboardButton(text="🏪 إدارة سوق الأعضاء", callback_data="adm:mkt_panel"),
            ],
            [
                InlineKeyboardButton(text="🗑️ حذف عروض السوق", callback_data="adm:mkt_manage"),
                InlineKeyboardButton(text="📞 حساب الدعم", callback_data="adm:sup"),
            ],
            [
                InlineKeyboardButton(text="👥 الإحالات والرسوم", callback_data="adm:ref_cfg"),
                InlineKeyboardButton(text="📢 بث جماعي", callback_data="adm:broadcast"),
            ],
            [
                InlineKeyboardButton(text="🛠️ وضع الصيانة", callback_data="adm:maint"),
                InlineKeyboardButton(text="📊 الإحصائيات الكاملة", callback_data="adm:stats"),
            ],
        ]
    )


# ================= حالات FSM =================
class Form(StatesGroup):
    search_query = State()
    promo_code = State()

    # سوق الأعضاء: اسم -> وصف -> سعر حر (دولار/دينار/فليكسي...) -> حساب التواصل -> صورة
    mkt_title = State()
    mkt_desc = State()
    mkt_price_text = State()
    mkt_contact = State()
    mkt_photo = State()

    # إدارة سوق الأعضاء من المالك
    mkt_cfg_list_fee = State()
    mkt_cfg_buy_fee = State()

    # إضافة منتج (تسليم يدوي فقط، بدون مخزون)
    wiz_cat = State()
    wiz_name = State()
    wiz_desc = State()
    wiz_photo = State()
    wiz_price = State()
    wiz_contact = State()

    # إنشاء كود نقاط خطوة بخطوة: نقاط -> مستخدمين -> كود أو تخطي
    promo_wiz_points = State()
    promo_wiz_users = State()
    promo_wiz_code = State()

    # إدارة النقاط وأسعارها وحساب الشراء
    pts_cfg_contact = State()
    pts_cfg_method_points = State()
    pts_cfg_method_price = State()
    pts_cfg_gp_link = State()

    adm_cat_add = State()
    adm_cat_rename = State()
    adm_user_ban = State()
    adm_task_add = State()
    adm_fsub_add = State()
    adm_ad_channel = State()
    adm_support = State()
    adm_ref_cfg = State()
    adm_broadcast = State()


router = Router()


async def get_buy_points_contact_info(bot: Bot) -> tuple[str, Optional[str], str]:
    custom = (await db.get_setting("points_buy_contact", "")).strip()
    if custom and custom.lower() not in ("مالك", "owner", "-"):
        clean_u = custom.lstrip("@")
        if clean_u.isdigit():
            return f"<code>{clean_u}</code>", f"tg://user?id={clean_u}", clean_u
        return f"@{html.escape(clean_u)}", f"https://t.me/{clean_u}", clean_u

    try:
        owner_chat = await bot.get_chat(OWNER_ID)
        if getattr(owner_chat, "username", None):
            u = str(owner_chat.username).lstrip("@")
            return f"@{html.escape(u)}", f"https://t.me/{u}", u
    except Exception:
        pass
    return f"المالك (<code>{OWNER_ID}</code>)", None, str(OWNER_ID)


async def show_product_card(bot: Bot, chat_id: int, product_id: int) -> None:
    p = await db.fetch_one("SELECT * FROM products WHERE id = ? AND is_active = 1", (product_id,))
    if not p:
        await bot.send_message(chat_id, "❌ المنتج غير متاح حالياً.")
        return

    avg_row = await db.fetch_one(
        "SELECT ROUND(AVG(rating), 1) AS avg_r, COUNT(*) AS cnt FROM orders WHERE product_id = ? AND rating IS NOT NULL",
        (product_id,),
    )
    rating_txt = (
        f"⭐ التقييم: <code>{avg_row['avg_r']}</code>/5 ({avg_row['cnt']} تقييم)"
        if avg_row and avg_row["cnt"]
        else "⭐ التقييم: لا توجد تقييمات بعد"
    )
    clean_contact = str(p["contact_username"]).strip().lstrip("@") if p.get("contact_username") else ""
    contact_line = f"\n👤 حساب التواصل: @{html.escape(clean_contact)}" if clean_contact else ""

    txt = (
        f"📦 <b>{html.escape(str(p['name']))}</b>\n"
        f"📝 {html.escape(str(p['description'] or '-'))}\n"
        f"💰 السعر: <code>{p['price_points']}</code> نقطة\n"
        f"🚚 التسليم: يدوي{contact_line}\n"
        f"{rating_txt}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🟩 شراء الآن", callback_data=f"buy:{product_id}:1")]
        ]
    )
    if p.get("photo_file_id"):
        await bot.send_photo(chat_id, p["photo_file_id"], caption=txt, reply_markup=kb, parse_mode=ParseMode.HTML)
    else:
        await bot.send_message(chat_id, txt, reply_markup=kb, parse_mode=ParseMode.HTML)


async def show_market_listing_card(bot: Bot, chat_id: int, viewer_id: int, listing_id: int) -> bool:
    it = await db.fetch_one("SELECT * FROM member_listings WHERE id = ? AND status = 'approved'", (listing_id,))
    if not it:
        return False

    _, buy_fee = await get_market_fees()
    seller = await db.fetch_one("SELECT username, full_name FROM users WHERE user_id = ?", (int(it["seller_id"]),))
    seller_info = format_user_mention(
        int(it["seller_id"]),
        seller.get("full_name") if seller else None,
        seller.get("username") if seller else None,
    )
    price_disp = html.escape(str(it.get("price_text") or "حسب الاتفاق"))

    perms = await db.get_admin_perms(viewer_id)
    btn_row: list[InlineKeyboardButton] = [
        InlineKeyboardButton(text=f"🟩 شراء العرض (رسوم: {buy_fee}ن)", callback_data=f"mkt_buy:{listing_id}")
    ]
    if perms or int(it["seller_id"]) == viewer_id:
        btn_row.append(InlineKeyboardButton(text="🗑️ حذف العرض", callback_data=f"mkt_del:{listing_id}"))

    txt = (
        f"🏪 <b>{html.escape(str(it['title']))}</b>\n"
        f"📝 {html.escape(str(it['description'] or '-'))}\n"
        f"💵 السعر المطلوب: <b>{price_disp}</b>\n"
        f"💳 رسوم الشراء من رصيدك: <code>{buy_fee}</code> نقطة\n"
        f"👤 البائع: {seller_info}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[btn_row])
    if it.get("photo_file_id"):
        await bot.send_photo(chat_id, it["photo_file_id"], caption=txt, reply_markup=kb, parse_mode=ParseMode.HTML)
    else:
        await bot.send_message(chat_id, txt, reply_markup=kb, parse_mode=ParseMode.HTML)
    return True


# ================= شراء النقاط للأعضاء =================
PAYMENT_METHODS_META = {
    "google_play": ("1️⃣ دولار قوقل بلاي", "google_play_points", "google_play_price"),
    "flexy": ("2️⃣ فليكسي", "flexy_points", "flexy_price"),
    "paypal": ("3️⃣ دولار بيبات", "paypal_points", "paypal_price"),
    "binance": ("4️⃣ دولار بينانس", "binance_points", "binance_price"),
    "stars": ("5️⃣ نجوم تلغرام", "stars_points", "stars_price"),
}


async def send_buy_points_menu(bot: Bot, chat_id: int) -> None:
    gp_pts = await db.get_setting("google_play_points", "100")
    gp_prc = await db.get_setting("google_play_price", "1$")
    gp_lnk = (await db.get_setting("google_play_link", "")).strip()

    fl_pts = await db.get_setting("flexy_points", "100")
    fl_prc = await db.get_setting("flexy_price", "200 دج")

    pp_pts = await db.get_setting("paypal_points", "100")
    pp_prc = await db.get_setting("paypal_price", "1$")

    bn_pts = await db.get_setting("binance_points", "100")
    bn_prc = await db.get_setting("binance_price", "1 USDT")

    st_pts = await db.get_setting("stars_points", "100")
    st_prc = await db.get_setting("stars_price", "50 نجمة")

    contact_label, contact_url, _ = await get_buy_points_contact_info(bot)

    gp_link_line = f"\n🔗 رابط الدفع: {html.escape(gp_lnk)}" if gp_lnk else ""

    txt = (
        "💎 <b>أسعار شراء النقاط وطرق الدفع المتاحة:</b>\n\n"
        f"1️⃣ <b>دولار قوقل بلاي:</b> <code>{html.escape(gp_pts)}</code> نقطة مقابل <b>{html.escape(gp_prc)}</b>{gp_link_line}\n"
        f"2️⃣ <b>فليكسي:</b> <code>{html.escape(fl_pts)}</code> نقطة مقابل <b>{html.escape(fl_prc)}</b>\n"
        f"3️⃣ <b>دولار بيبات:</b> <code>{html.escape(pp_pts)}</code> نقطة مقابل <b>{html.escape(pp_prc)}</b>\n"
        f"4️⃣ <b>دولار بينانس:</b> <code>{html.escape(bn_pts)}</code> نقطة مقابل <b>{html.escape(bn_prc)}</b>\n"
        f"5️⃣ <b>نجوم تلغرام:</b> <code>{html.escape(st_pts)}</code> نقطة مقابل <b>{html.escape(st_prc)}</b>\n\n"
        f"📩 <b>حساب الشراء والتواصل:</b> {contact_label}\n"
        "اختر وسيلة الدفع لإرسال طلب شراء أو التواصل مباشرة:"
    )

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="1️⃣ قوقل بلاي", callback_data="buy_pts:google_play"),
            InlineKeyboardButton(text="2️⃣ فليكسي", callback_data="buy_pts:flexy"),
        ],
        [
            InlineKeyboardButton(text="3️⃣ بيبات", callback_data="buy_pts:paypal"),
            InlineKeyboardButton(text="4️⃣ بينانس", callback_data="buy_pts:binance"),
        ],
        [
            InlineKeyboardButton(text="5️⃣ نجوم تلغرام", callback_data="buy_pts:stars"),
        ],
    ]
    if gp_lnk.startswith(("https://", "http://")):
        rows.append([InlineKeyboardButton(text="💳 رابط دفع قوقل بلاي", url=gp_lnk)])
    if contact_url:
        rows.append([InlineKeyboardButton(text="📩 تواصل للشراء الآن", url=contact_url)])

    await bot.send_message(
        chat_id,
        txt,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )


@router.message(F.text == "💎 شراء النقاط")
async def msg_buy_points(message: Message, bot: Bot) -> None:
    if not message.from_user or not await check_fsub(bot, message.from_user.id, message):
        return
    await send_buy_points_menu(bot, message.chat.id)


@router.callback_query(F.data.startswith("buy_pts:"))
async def cb_buy_points_method(call: CallbackQuery, bot: Bot) -> None:
    if not call.from_user or not call.data:
        return
    method_key = call.data.split(":", 1)[1]
    meta = PAYMENT_METHODS_META.get(method_key)
    if not meta:
        await call.answer("وسيلة دفع غير معروفة.", show_alert=True)
        return

    method_title, pts_key, prc_key = meta
    pts_val = await db.get_setting(pts_key, "100")
    prc_val = await db.get_setting(prc_key, "-")
    gp_lnk = (await db.get_setting("google_play_link", "")).strip() if method_key == "google_play" else ""
    contact_label, contact_url, target_handle = await get_buy_points_contact_info(bot)

    extra_lnk = f"\n🔗 رابط الدفع: {html.escape(gp_lnk)}" if gp_lnk else ""
    detail_txt = (
        f"💎 <b>تفاصيل باقة الشراء — {html.escape(method_title)}</b>\n\n"
        f"💰 <b>عدد النقاط:</b> <code>{html.escape(pts_val)}</code> نقطة\n"
        f"💵 <b>السعر:</b> <b>{html.escape(prc_val)}</b>{extra_lnk}\n"
        f"📩 <b>حساب التواصل للشراء:</b> {contact_label}\n\n"
        "يمكنك التواصل مع الحساب المحدد لإتمام الدفع واستلام النقاط."
    )
    rows: list[list[InlineKeyboardButton]] = []
    if gp_lnk.startswith(("https://", "http://")):
        rows.append([InlineKeyboardButton(text="💳 فتح رابط الدفع", url=gp_lnk)])
    if contact_url:
        rows.append([InlineKeyboardButton(text="📩 تواصل مع مسؤول الشراء", url=contact_url)])
    rows.append([InlineKeyboardButton(text="📤 إرسال إشعار طلب شراء", callback_data=f"req_pts:{method_key}")])

    if call.message:
        await call.message.answer(
            detail_txt,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode=ParseMode.HTML,
        )

    u_tag = f"@{html.escape(call.from_user.username)}" if call.from_user.username else "لا يوجد"
    notif_txt = (
        "💎 <b>طلب شراء نقاط جديد</b>\n\n"
        f"👤 <b>العضو:</b> {html.escape(call.from_user.full_name)} ({u_tag})\n"
        f"🆔 <b>المعرف:</b> <code>{call.from_user.id}</code>\n"
        f"💳 <b>الطريقة:</b> {html.escape(method_title)}\n"
        f"💰 <b>النقاط:</b> <code>{html.escape(pts_val)}</code> نقطة\n"
        f"💵 <b>السعر:</b> <b>{html.escape(prc_val)}</b>\n"
        f"📌 <b>الحساب المحدد:</b> {contact_label}"
    )
    try:
        await bot.send_message(OWNER_ID, notif_txt, parse_mode=ParseMode.HTML)
    except Exception:
        pass

    if target_handle.isdigit() and int(target_handle) != OWNER_ID:
        try:
            await bot.send_message(int(target_handle), notif_txt, parse_mode=ParseMode.HTML)
        except Exception:
            pass

    await call.answer("✅ تم عرض تفاصيل السعر وإرسال طلب الشراء.", show_alert=False)


@router.callback_query(F.data.startswith("req_pts:"))
async def cb_req_points_confirm(call: CallbackQuery, bot: Bot) -> None:
    if not call.from_user or not call.data:
        return
    method_key = call.data.split(":", 1)[1]
    meta = PAYMENT_METHODS_META.get(method_key)
    if not meta:
        await call.answer("غير متاح.", show_alert=True)
        return
    method_title, pts_key, prc_key = meta
    pts_val = await db.get_setting(pts_key, "100")
    prc_val = await db.get_setting(prc_key, "-")
    contact_label, _, _ = await get_buy_points_contact_info(bot)

    await call.answer(
        f"تم إرسال طلبك ({method_title}: {pts_val} نقطة مقابل {prc_val}). تواصل مع {html.unescape(re.sub('<[^<]+?>', '', contact_label))}.",
        show_alert=True,
    )


# ================= البداية والتحقق =================
@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    if not message.from_user:
        return
    u = message.from_user
    parts = (message.text or "").split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ""

    ref_id: Optional[int] = None
    prod_deeplink_id: Optional[int] = None
    mkt_deeplink_id: Optional[int] = None
    if payload.startswith("ref_") and payload[4:].isdigit():
        ref_id = int(payload[4:])
    elif payload.startswith("prod_") and payload[5:].isdigit():
        prod_deeplink_id = int(payload[5:])
    elif payload.startswith("mkt_") and payload[4:].isdigit():
        mkt_deeplink_id = int(payload[4:])

    db_u, _ = await db.upsert_user(u.id, u.username, u.full_name, referrer_id=ref_id)
    if not db_u.get("is_verified") and u.id != OWNER_ID:
        await send_captcha(message, u.id, edit=False)
        return

    ref_res = await db.claim_referral(u.id)
    if ref_res and ref_res["reward"] > 0:
        try:
            await bot.send_message(
                ref_res["referrer_id"],
                f"🎉 حصلت على <b>{ref_res['reward']}</b> نقطة من إحالة جديدة!",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass

    if not await check_fsub(bot, u.id, message):
        return

    perms = await db.get_admin_perms(u.id)
    await message.answer(
        f"🚀 <b>أهلاً بك في NOVA STORE</b>\n"
        f"👤 الاسم: <b>{html.escape(str(db_u['full_name']))}</b>\n"
        f"💰 رصيدك: <code>{db_u['points']}</code> نقطة",
        reply_markup=main_menu_kb(perms is not None),
        parse_mode=ParseMode.HTML,
    )
    if prod_deeplink_id:
        await show_product_card(bot, message.chat.id, prod_deeplink_id)
    elif mkt_deeplink_id:
        ok = await show_market_listing_card(bot, message.chat.id, u.id, mkt_deeplink_id)
        if not ok:
            await message.answer("❌ هذا العرض لم يعد متاحاً في سوق الأعضاء.")


@router.callback_query(F.data.startswith("cap:"))
async def cb_captcha(call: CallbackQuery, bot: Bot) -> None:
    if not call.from_user or not call.data or not call.message:
        return
    _, uid_s, ok_s = call.data.split(":")
    if call.from_user.id != int(uid_s):
        await call.answer("هذا الاختبار غير مخصص لك.", show_alert=True)
        return

    res = await db.record_captcha(call.from_user.id, ok_s == "1")
    if res.get("passed"):
        await call.answer("✅ تم التحقق بنجاح!")
        try:
            await call.message.delete()
        except Exception:
            pass
        ref_res = await db.claim_referral(call.from_user.id)
        if ref_res and ref_res["reward"] > 0:
            try:
                await bot.send_message(
                    ref_res["referrer_id"],
                    f"🎉 حصلت على <b>{ref_res['reward']}</b> نقطة من إحالة جديدة!",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        if not await check_fsub(bot, call.from_user.id, call):
            return
        perms = await db.get_admin_perms(call.from_user.id)
        u = await db.fetch_one("SELECT * FROM users WHERE user_id = ?", (call.from_user.id,))
        await call.message.answer(
            f"🚀 <b>مرحباً بك في NOVA STORE</b>\n💰 رصيدك: <code>{u['points'] if u else 0}</code> نقطة",
            reply_markup=main_menu_kb(perms is not None),
            parse_mode=ParseMode.HTML,
        )
    elif res.get("temp_banned"):
        await call.answer(f"🚫 حظر مؤقت لمدة {res.get('minutes', 15)} دقيقة.", show_alert=True)
    else:
        await call.answer(f"❌ إجابة خاطئة. المحاولات المتبقية: {res.get('remaining', 1)}", show_alert=True)
        await send_captcha(call.message, call.from_user.id, edit=True)


@router.callback_query(F.data == "check_fsub")
async def cb_check_fsub(call: CallbackQuery, bot: Bot) -> None:
    if not call.from_user or not call.message:
        return
    if await check_fsub(bot, call.from_user.id, call):
        await call.answer("✅ تم التحقق من الاشتراك!")
        perms = await db.get_admin_perms(call.from_user.id)
        await call.message.answer("🚀 أهلاً بك في NOVA STORE!", reply_markup=main_menu_kb(perms is not None))


# ================= المتجر والتقييم =================
@router.message(F.text == "🛒 المتجر")
async def msg_store(message: Message, bot: Bot) -> None:
    if not message.from_user or not await check_fsub(bot, message.from_user.id, message):
        return
    cats = await db.fetch_all("SELECT * FROM categories WHERE is_active = 1 ORDER BY id ASC")
    if not cats:
        await message.answer("🛒 لا توجد أقسام متاحة حالياً.")
        return
    rows = [[InlineKeyboardButton(text=f"🟩 {c['name']}", callback_data=f"cat:{c['id']}")] for c in cats]
    rows.append([InlineKeyboardButton(text="🔎 بحث", callback_data="search_ask")])
    await message.answer(
        "🛒 <b>أقسام NOVA STORE:</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("cat:"))
async def cb_category(call: CallbackQuery) -> None:
    if not call.message or not call.data:
        return
    cid = int(call.data.split(":")[1])
    prods = await db.fetch_all("SELECT * FROM products WHERE category_id = ? AND is_active = 1 ORDER BY id DESC", (cid,))
    if not prods:
        await call.answer("لا توجد منتجات في هذا القسم.", show_alert=True)
        return
    rows = [
        [
            InlineKeyboardButton(
                text=f"🟦 {p['name']} ({p['price_points']}ن)",
                callback_data=f"prod:{p['id']}",
            )
        ]
        for p in prods
    ]
    await call.message.answer(
        "📦 <b>اختر منتجاً:</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


@router.message(F.text == "⭐ المنتجات المميزة")
async def msg_featured(message: Message, bot: Bot) -> None:
    if not message.from_user or not await check_fsub(bot, message.from_user.id, message):
        return
    prods = await db.fetch_all("SELECT * FROM products WHERE is_active = 1 AND is_featured = 1 ORDER BY id DESC")
    if not prods:
        await message.answer("⭐ لا توجد منتجات مميزة حالياً.")
        return
    rows = [[InlineKeyboardButton(text=f"⭐ {p['name']} ({p['price_points']}ن)", callback_data=f"prod:{p['id']}")] for p in prods]
    await message.answer(
        "⭐ <b>المنتجات المميزة:</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("prod:"))
async def cb_product(call: CallbackQuery, bot: Bot) -> None:
    if not call.message or not call.data:
        return
    pid = int(call.data.split(":")[1])
    await show_product_card(bot, call.message.chat.id, pid)
    await call.answer()


@router.callback_query(F.data.startswith("buy:"))
async def cb_buy(call: CallbackQuery, bot: Bot) -> None:
    if not call.from_user or not call.message or not call.data:
        return
    if not await check_fsub(bot, call.from_user.id, call):
        return
    _, pid_s, qty_s = call.data.split(":")
    res = await db.execute_purchase(
        call.from_user.id,
        int(pid_s),
        int(qty_s),
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    if not res.get("ok"):
        await call.answer(res.get("error", "تعذر إتمام الشراء."), show_alert=True)
        return

    oid = int(res["order_id"])
    rate_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"{i}⭐", callback_data=f"rate:{oid}:{i}") for i in range(1, 6)]
        ]
    )

    clean_c = str(res["contact_username"]).strip().lstrip("@") if res.get("contact_username") else ""
    owner_contact = f"@{html.escape(clean_c)}" if clean_c else f"المالك (<code>{OWNER_ID}</code>)"

    await call.message.answer(
        f"✅ <b>تم الشراء بنجاح!</b>\n"
        f"📦 المنتج: <b>{html.escape(str(res['product_name']))}</b>\n"
        f"💰 المخصوم: <code>{res['total_points']}</code> نقطة | رصيدك المتبقي: <code>{res['remaining_points']}</code> نقطة\n"
        f"📩 تواصل مع المالك ({owner_contact}) لكي يسلمك المنتج.\n\n"
        f"قيّم المنتج:",
        reply_markup=rate_kb,
        parse_mode=ParseMode.HTML,
    )

    await publish_purchase_ad(bot, res, call.from_user.id)

    buyer_u = f"@{html.escape(str(res['buyer_username']))}" if res.get("buyer_username") else "لا يوجد"
    try:
        await bot.send_message(
            OWNER_ID,
            f"🛒 <b>عملية شراء جديدة</b>\n"
            f"👤 الاسم: <b>{html.escape(str(res['buyer_name']))}</b>\n"
            f"🔹 اليوزر: {buyer_u}\n"
            f"🆔 الآيدي: <code>{call.from_user.id}</code>\n"
            f"📦 المنتج المشترى: <b>{html.escape(str(res['product_name']))}</b>\n"
            f"💰 النقاط المخصومة: <code>{res['total_points']}</code> نقطة\n"
            f"🧾 رقم الطلب: <code>#{oid}</code>",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass
    await call.answer("✅ تم الشراء بنجاح!")


@router.callback_query(F.data.startswith("rate:"))
async def cb_rate(call: CallbackQuery, bot: Bot) -> None:
    if not call.from_user or not call.data:
        return
    _, oid_s, stars_s = call.data.split(":")
    oid = int(oid_s)
    stars = int(stars_s)
    await db.execute_write(
        "UPDATE orders SET rating = ? WHERE id = ? AND user_id = ?",
        (stars, oid, call.from_user.id),
    )
    await publish_rating_ad(
        bot,
        user_id=call.from_user.id,
        full_name=call.from_user.full_name,
        username=call.from_user.username,
        order_id=oid,
        stars=stars,
    )
    await call.answer(f"شكراً لتقييمك ({stars}⭐)!", show_alert=True)


@router.callback_query(F.data == "search_ask")
async def cb_search_ask(call: CallbackQuery, state: FSMContext) -> None:
    if not call.message:
        return
    await state.set_state(Form.search_query)
    await call.message.answer("🔎 أرسل اسم المنتج للبحث:")
    await call.answer()


@router.message(Form.search_query)
async def msg_search_run(message: Message, state: FSMContext) -> None:
    await state.clear()
    pat = f"%{(message.text or '').strip()}%"
    rows = await db.fetch_all(
        "SELECT id, name, price_points FROM products WHERE is_active = 1 AND (name LIKE ? OR description LIKE ?) LIMIT 20",
        (pat, pat),
    )
    if not rows:
        await message.answer("❌ لا توجد منتجات مطابقة.")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=f"🟦 {r['name']} ({r['price_points']}ن)", callback_data=f"prod:{r['id']}")] for r in rows]
    )
    await message.answer("🔍 <b>نتائج البحث:</b>", reply_markup=kb, parse_mode=ParseMode.HTML)


# ================= الحساب والمحفظة والإحالات والمهام والأكواد =================
@router.message(F.text.in_({"👤 حسابي", "💰 محفظتي ورصيدي"}))
async def msg_account_wallet(message: Message, bot: Bot) -> None:
    if not message.from_user or not await check_fsub(bot, message.from_user.id, message):
        return
    u = await db.fetch_one("SELECT * FROM users WHERE user_id = ?", (message.from_user.id,))
    if not u:
        return
    ref_cnt_row = await db.fetch_one("SELECT COUNT(*) AS c FROM referrals WHERE referrer_id = ?", (u["user_id"],))
    ref_earn_row = await db.fetch_one(
        "SELECT COALESCE(SUM(reward_points), 0) AS s FROM referrals WHERE referrer_id = ?", (u["user_id"],)
    )
    txs = await db.fetch_all(
        "SELECT points, description FROM transactions WHERE user_id = ? ORDER BY id DESC LIMIT 5", (u["user_id"],)
    )
    me = await bot.get_me()
    ref_link = f"https://t.me/{me.username}?start=ref_{u['user_id']}" if me.username else f"/start ref_{u['user_id']}"
    tx_txt = "\n".join(f"• <code>{t['points']:+}</code>ن — {html.escape(str(t['description']))}" for t in txs) or "لا توجد عمليات بعد."

    await message.answer(
        f"💰 <b>حسابك ومحفظتك — NOVA STORE</b>\n"
        f"🆔 المعرف: <code>{u['user_id']}</code>\n"
        f"💎 الرصيد الحالي: <code>{u['points']}</code> نقطة\n"
        f"📈 إجمالي المكتسب: <code>{u['total_earned']}</code> نقطة\n"
        f"📉 إجمالي المصروف: <code>{u['total_spent']}</code> نقطة\n"
        f"👥 عدد الإحالات: <code>{ref_cnt_row['c'] if ref_cnt_row else 0}</code> | أرباح الإحالات: <code>{ref_earn_row['s'] if ref_earn_row else 0}</code>ن\n"
        f"🔗 رابط الإحالة الخاص بك:\n{html.escape(ref_link)}\n\n"
        f"🧾 <b>آخر العمليات:</b>\n{tx_txt}",
        parse_mode=ParseMode.HTML,
    )


@router.message(F.text == "📦 طلباتي")
async def msg_orders(message: Message, bot: Bot) -> None:
    if not message.from_user or not await check_fsub(bot, message.from_user.id, message):
        return
    rows = await db.fetch_all("SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT 10", (message.from_user.id,))
    if not rows:
        await message.answer("📦 لا توجد طلبات سابقة.")
        return
    lines = [
        f"• <code>#{r['id']}</code> <b>{html.escape(str(r['product_name']))}</b> (x{r['quantity']}) — "
        f"<code>{r['total_points']}</code>ن — <code>{html.escape(str(r['status']))}</code>"
        for r in rows
    ]
    await message.answer("📦 <b>سجل مشترياتك وطلباتك:</b>\n" + "\n".join(lines), parse_mode=ParseMode.HTML)


@router.message(F.text == "🎁 جمع النقاط")
async def msg_tasks(message: Message, bot: Bot) -> None:
    if not message.from_user or not await check_fsub(bot, message.from_user.id, message):
        return
    tasks = await db.fetch_all("SELECT * FROM tasks WHERE is_active = 1 AND completions_count < max_completions")
    if not tasks:
        await message.answer("🎁 لا توجد مهام تمويل متاحة حالياً.")
        return
    rows = [
        [
            InlineKeyboardButton(text=f"📢 {t['title']} (+{t['reward_points']}ن)", url=t["invite_link"]),
            InlineKeyboardButton(text="🟩 تحقق", callback_data=f"task_chk:{t['id']}"),
        ]
        for t in tasks
    ]
    await message.answer(
        "🎁 <b>مهام الاشتراك وقنوات التمويل:</b>\nاشترك ثم اضغط تحقق لاستلام النقاط:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("task_chk:"))
async def cb_task_check(call: CallbackQuery, bot: Bot) -> None:
    if not call.from_user or not call.data:
        return
    tid = int(call.data.split(":")[1])
    t = await db.fetch_one("SELECT * FROM tasks WHERE id = ? AND is_active = 1", (tid,))
    if not t or int(t["completions_count"]) >= int(t["max_completions"]):
        await call.answer("المهمة غير متاحة أو مكتملة.", show_alert=True)
        return
    done = await db.fetch_one(
        "SELECT id FROM task_completions WHERE task_id = ? AND user_id = ?", (tid, call.from_user.id)
    )
    if done:
        await call.answer("لقد حصلت على مكافأة هذه المهمة مسبقاً.", show_alert=True)
        return

    target = parse_chat_target(str(t["chat_id"]))
    try:
        m = await bot.get_chat_member(target, call.from_user.id)
        if m.status in ("left", "kicked"):
            await call.answer("❌ لم يتم رصد اشتراكك بعد. اشترك أولاً ثم تحقق.", show_alert=True)
            return
    except Exception:
        await call.answer("⚠️ تعذر التحقق من الاشتراك حالياً.", show_alert=True)
        return

    await db.execute_write(
        "INSERT OR IGNORE INTO task_completions (task_id, user_id, reward_points, completed_at) VALUES (?, ?, ?, ?)",
        (tid, call.from_user.id, int(t["reward_points"]), utc_now()),
    )
    await db.execute_write("UPDATE tasks SET completions_count = completions_count + 1 WHERE id = ?", (tid,))
    await db.adjust_points(call.from_user.id, int(t["reward_points"]), "task", f"مهمة: {t['title']}")
    await call.answer(f"✅ مبروك! حصلت على {t['reward_points']} نقطة.", show_alert=True)


@router.message(F.text == "🎫 إدخال كود النقاط")
async def msg_promo_ask(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.from_user or not await check_fsub(bot, message.from_user.id, message):
        return
    await state.set_state(Form.promo_code)
    await message.answer("🎫 أرسل كود النقاط:")


@router.message(Form.promo_code)
async def msg_promo_redeem(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not message.from_user:
        return
    code = (message.text or "").strip().upper()
    p = await db.fetch_one("SELECT * FROM promo_codes WHERE code = ? AND is_active = 1", (code,))
    if not p or int(p["used_count"]) >= int(p["max_uses"]):
        await message.answer("❌ الكود غير صالح أو انتهى حده.")
        return
    if p.get("expires_at"):
        try:
            exp = datetime.fromisoformat(str(p["expires_at"]))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > exp:
                await message.answer("❌ انتهت صلاحية هذا الكود.")
                return
        except ValueError:
            pass
    used = await db.fetch_one(
        "SELECT id FROM promo_redemptions WHERE promo_id = ? AND user_id = ?", (p["id"], message.from_user.id)
    )
    if used:
        await message.answer("❌ لقد استخدمت هذا الكود سابقاً.")
        return

    pts = int(p["points"])
    await db.execute_write(
        "INSERT INTO promo_redemptions (promo_id, user_id, points, redeemed_at) VALUES (?, ?, ?, ?)",
        (p["id"], message.from_user.id, pts, utc_now()),
    )
    await db.execute_write("UPDATE promo_codes SET used_count = used_count + 1 WHERE id = ?", (p["id"],))
    await db.adjust_points(message.from_user.id, pts, "promo", f"كود شحن: {code}")
    await message.answer(f"✅ تم شحن <code>{pts}</code> نقطة إلى رصيدك!", parse_mode=ParseMode.HTML)


# ================= سوق الأعضاء =================
async def get_market_fees() -> tuple[int, int]:
    list_fee_raw = await db.get_setting("member_market_list_fee", "0")
    buy_fee_raw = await db.get_setting("member_market_buy_fee", "3")
    list_fee = int(list_fee_raw) if list_fee_raw.isdigit() else 0
    buy_fee = int(buy_fee_raw) if buy_fee_raw.isdigit() else 3
    return list_fee, buy_fee


@router.message(F.text == "🏪 سوق الأعضاء")
async def msg_market(message: Message, bot: Bot) -> None:
    if not message.from_user or not await check_fsub(bot, message.from_user.id, message):
        return
    list_fee, buy_fee = await get_market_fees()
    items = await db.fetch_all("SELECT * FROM member_listings WHERE status = 'approved' ORDER BY id DESC LIMIT 15")
    rows = [
        [InlineKeyboardButton(text=f"🟩 إضافة عرض جديد (رسوم النشر: {list_fee}ن)", callback_data="mkt_add")]
    ]
    for it in items:
        price_disp = str(it.get("price_text") or "").strip() or "حسب الاتفاق"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🟦 {it['title']} — {price_disp}",
                    callback_data=f"mkt_view:{it['id']}",
                )
            ]
        )
    await message.answer(
        "🏪 <b>سوق الأعضاء:</b>\n"
        f"• رسوم نشر العرض: <code>{list_fee}</code> نقطة\n"
        f"• رسوم طلب الشراء: <code>{buy_fee}</code> نقطة\n"
        "• الأسعار المعروضة من الأعضاء حسب طريقتهم (دولار، دينار، فليكسي، إلخ) والتسليم عبر التواصل المباشر.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("mkt_view:"))
async def cb_mkt_view(call: CallbackQuery, bot: Bot) -> None:
    if not call.from_user or not call.message or not call.data:
        return
    lid = int(call.data.split(":")[1])
    ok = await show_market_listing_card(bot, call.message.chat.id, call.from_user.id, lid)
    if not ok:
        await call.answer("العرض غير متاح أو تم حذفه.", show_alert=True)
        return
    await call.answer()


@router.callback_query(F.data.startswith("mkt_del:"))
async def cb_mkt_delete(call: CallbackQuery) -> None:
    if not call.from_user or not call.data:
        return
    lid = int(call.data.split(":")[1])
    it = await db.fetch_one("SELECT seller_id FROM member_listings WHERE id = ?", (lid,))
    if not it:
        await call.answer("العرض غير موجود.", show_alert=True)
        return
    perms = await db.get_admin_perms(call.from_user.id)
    if not perms and int(it["seller_id"]) != call.from_user.id:
        await call.answer("غير مصرح لك بحذف هذا العرض.", show_alert=True)
        return
    await db.execute_write("DELETE FROM member_listings WHERE id = ?", (lid,))
    if call.message:
        try:
            await call.message.delete()
        except Exception:
            pass
    await call.answer("🗑️ تم حذف العرض من سوق الأعضاء.", show_alert=True)


@router.callback_query(F.data == "mkt_add")
async def cb_mkt_add(call: CallbackQuery, state: FSMContext) -> None:
    if not call.from_user or not call.message:
        return
    list_fee, _ = await get_market_fees()
    if list_fee > 0:
        u = await db.fetch_one("SELECT points FROM users WHERE user_id = ?", (call.from_user.id,))
        if not u or int(u["points"]) < list_fee:
            await call.answer(f"❌ رصيدك غير كافٍ لدفع رسوم النشر ({list_fee} نقطة).", show_alert=True)
            return
    await state.clear()
    await state.set_state(Form.mkt_title)
    await call.message.answer(
        f"📝 أرسل <b>اسم المنتج أو العرض</b>:\n(رسوم نشر العرض المحددة من المالك: <code>{list_fee}</code> نقطة)",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


@router.message(Form.mkt_title)
async def msg_mkt_title(message: Message, state: FSMContext) -> None:
    title = (message.text or "").strip()
    if not title:
        await message.answer("❌ أرسل اسماً صحيحاً للعرض.")
        return
    await state.update_data(mkt_title=title)
    await state.set_state(Form.mkt_desc)
    await message.answer("📄 أرسل <b>وصف العرض</b>:", parse_mode=ParseMode.HTML)


@router.message(Form.mkt_desc)
async def msg_mkt_desc(message: Message, state: FSMContext) -> None:
    desc = (message.text or "").strip()
    if not desc:
        await message.answer("❌ أرسل وصفاً للعرض.")
        return
    await state.update_data(mkt_desc=desc)
    await state.set_state(Form.mkt_price_text)
    await message.answer(
        "💵 أرسل <b>السعر الذي تريده</b> بالطريقة التي تناسبك (مثال: <code>5$</code> أو <code>1500 دج</code> أو <code>فليكسي 200</code> أو <code>50 نجمة</code>):",
        parse_mode=ParseMode.HTML,
    )


@router.message(Form.mkt_price_text)
async def msg_mkt_price_text(message: Message, state: FSMContext) -> None:
    price_txt = (message.text or "").strip()
    if not price_txt:
        await message.answer("❌ أرسل السعر المطلوب (مثال: <code>5$</code> أو <code>500 دج</code> أو <code>فليكسي</code>).", parse_mode=ParseMode.HTML)
        return
    await state.update_data(mkt_price_text=price_txt)
    await state.set_state(Form.mkt_contact)

    default_u = f"@{message.from_user.username}" if (message.from_user and message.from_user.username) else ""
    hint = f"\nأو اكتب <code>انا</code> لاستخدام حسابك الحالي (<code>{html.escape(default_u)}</code>)." if default_u else ""
    await message.answer(
        "📩 أرسل <b>يوزر حسابك أو معلومات التواصل</b> لكي يتواصل معك المشتري (مثال: <code>@username</code> أو رقم/تفاصيل التواصل):" + hint,
        parse_mode=ParseMode.HTML,
    )


@router.message(Form.mkt_contact)
async def msg_mkt_contact(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("❌ أرسل يوزر الحساب أو معلومات التواصل.")
        return
    if raw.lower() in ("انا", "أنا", "me") and message.from_user and message.from_user.username:
        contact_info = f"@{message.from_user.username.lstrip('@')}"
    else:
        contact_info = raw

    await state.update_data(mkt_contact=contact_info)
    await state.set_state(Form.mkt_photo)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⏭️ تخطي الصورة", callback_data="mkt_skip_photo")]])
    await message.answer(
        "🖼️ أرسل <b>صورة المنتج</b> لكي يراها المشتري، أو اضغط <b>تخطي الصورة</b>:",
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
    )


@router.message(Form.mkt_photo, F.photo)
async def msg_mkt_photo(message: Message, state: FSMContext, bot: Bot) -> None:
    photo_id = message.photo[-1].file_id if message.photo else None
    await state.update_data(mkt_photo=photo_id)
    await finalize_member_listing(message, state, bot)


@router.callback_query(Form.mkt_photo, F.data == "mkt_skip_photo")
async def cb_mkt_skip_photo(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.update_data(mkt_photo=None)
    if call.message:
        await finalize_member_listing(call.message, state, bot, actor_user=call.from_user)
    await call.answer()


async def finalize_member_listing(
    target_msg: Message,
    state: FSMContext,
    bot: Bot,
    actor_user: Optional[Any] = None,
) -> None:
    user = actor_user or target_msg.from_user
    if not user:
        await state.clear()
        return

    list_fee, _ = await get_market_fees()
    if list_fee > 0:
        ok, err = await db.adjust_points(user.id, -list_fee, "mkt_list_fee", "رسوم نشر عرض في سوق الأعضاء")
        if not ok:
            await state.clear()
            await target_msg.answer(f"❌ {err}")
            return

    d = await state.get_data()
    await state.clear()

    lid = await db.execute_write(
        """
        INSERT INTO member_listings (
            seller_id, title, description, photo_file_id, price_text, contact_info, fee_paid, status, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        """,
        (
            user.id,
            d["mkt_title"],
            d["mkt_desc"],
            d.get("mkt_photo"),
            d["mkt_price_text"],
            d["mkt_contact"],
            list_fee,
            utc_now(),
        ),
    )
    await target_msg.answer(
        f"✅ تم إرسال عرضك <code>#{lid}</code> إلى المالك للمراجعة.\n"
        f"💵 السعر: <b>{html.escape(str(d['mkt_price_text']))}</b>\n"
        f"📩 التواصل: <code>{html.escape(str(d['mkt_contact']))}</code>",
        parse_mode=ParseMode.HTML,
    )

    seller_mention = format_user_mention(user.id, user.full_name, user.username)
    try:
        cap = (
            f"🏪 <b>عرض جديد في سوق الأعضاء #{lid}</b>\n"
            f"👤 البائع: {seller_mention}\n"
            f"📦 العنوان: <b>{html.escape(str(d['mkt_title']))}</b>\n"
            f"📝 الوصف: {html.escape(str(d['mkt_desc']))}\n"
            f"💵 السعر: <b>{html.escape(str(d['mkt_price_text']))}</b>\n"
            f"📩 التواصل: <code>{html.escape(str(d['mkt_contact']))}</code>\n"
            f"💰 رسوم النشر المدفوعة: <code>{list_fee}</code> نقطة"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🟩 قبول العرض", callback_data=f"mkt_dec:{lid}:approved"),
                    InlineKeyboardButton(text="🟥 رفض العرض", callback_data=f"mkt_dec:{lid}:rejected"),
                ]
            ]
        )
        if d.get("mkt_photo"):
            await bot.send_photo(OWNER_ID, d["mkt_photo"], caption=cap, reply_markup=kb, parse_mode=ParseMode.HTML)
        else:
            await bot.send_message(OWNER_ID, cap, reply_markup=kb, parse_mode=ParseMode.HTML)
    except Exception:
        pass


@router.callback_query(F.data.startswith("mkt_dec:"))
async def cb_mkt_decide(call: CallbackQuery, bot: Bot) -> None:
    if not call.from_user or not call.data:
        return
    perms = await db.get_admin_perms(call.from_user.id)
    if not perms:
        await call.answer("غير مصرح.", show_alert=True)
        return
    _, lid_s, dec = call.data.split(":")
    lid = int(lid_s)
    it = await db.fetch_one("SELECT * FROM member_listings WHERE id = ?", (lid,))
    if not it:
        await call.answer("العرض غير موجود.", show_alert=True)
        return
    await db.execute_write("UPDATE member_listings SET status = ? WHERE id = ?", (dec, lid))
    try:
        msg_txt = (
            f"✅ تمت الموافقة على عرضك (<b>{html.escape(str(it['title']))}</b>) ونشره في سوق الأعضاء وقناة الإعلانات!"
            if dec == "approved"
            else f"❌ تم رفض عرضك (<b>{html.escape(str(it['title']))}</b>)."
        )
        await bot.send_message(int(it["seller_id"]), msg_txt, parse_mode=ParseMode.HTML)
    except Exception:
        pass

    if dec == "approved":
        await publish_market_listing_ad(bot, lid)

    await call.answer(f"تم تحديث العرض #{lid} إلى {dec}", show_alert=True)


@router.callback_query(F.data.startswith("mkt_buy:"))
async def cb_mkt_buy(call: CallbackQuery, bot: Bot) -> None:
    if not call.from_user or not call.data:
        return
    lid = int(call.data.split(":")[1])
    it = await db.fetch_one("SELECT * FROM member_listings WHERE id = ? AND status = 'approved'", (lid,))
    if not it:
        await call.answer("العرض غير متاح.", show_alert=True)
        return
    seller_id = int(it["seller_id"])
    if seller_id == call.from_user.id:
        await call.answer("لا يمكنك شراء عرضك الخاص.", show_alert=True)
        return

    _, buy_fee = await get_market_fees()
    ok, err = await db.adjust_points(
        call.from_user.id,
        -buy_fee,
        "member_buy_fee",
        f"رسوم طلب شراء عرض سوق #{lid}: {it['title']}",
    )
    if not ok:
        await call.answer(err, show_alert=True)
        return

    price_disp = html.escape(str(it.get("price_text") or "حسب الاتفاق"))
    seller_contact_raw = str(it.get("contact_info") or "").strip()
    seller_db = await db.fetch_one("SELECT username, full_name FROM users WHERE user_id = ?", (seller_id,))
    seller_u = f"@{seller_db['username']}" if (seller_db and seller_db.get("username")) else ""
    contact_display = seller_contact_raw or seller_u or f"ID: {seller_id}"

    buyer_mention = format_user_mention(
        call.from_user.id,
        call.from_user.full_name,
        call.from_user.username,
    )

    try:
        await bot.send_message(
            seller_id,
            "🔔 <b>طلب شراء جديد لعرضك في سوق الأعضاء!</b>\n\n"
            f"📦 <b>العرض:</b> <b>{html.escape(str(it['title']))}</b>\n"
            f"💵 <b>السعر المحدد:</b> <b>{price_disp}</b>\n"
            f"👤 <b>معلومات المشتري:</b> {buyer_mention}\n\n"
            "يمكنك التواصل مع المشتري لإتمام الاتفاق والتسليم.",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass

    buyer_msg = (
        "✅ <b>تم تسجيل طلب الشراء بنجاح!</b>\n"
        f"💳 تم خصم رسوم الشراء: <code>{buy_fee}</code> نقطة\n\n"
        f"📦 <b>العرض:</b> <b>{html.escape(str(it['title']))}</b>\n"
        f"💵 <b>السعر المطلوب:</b> <b>{price_disp}</b>\n"
        f"👤 <b>البائع:</b> {format_user_mention(seller_id, seller_db.get('full_name') if seller_db else None, seller_db.get('username') if seller_db else None)}\n"
        f"📩 <b>حساب/معلومات تواصل البائع:</b> <code>{html.escape(contact_display)}</code>\n\n"
        "تواصل مع البائع الآن لإتمام الدفع واستلام غرضك."
    )
    if call.message:
        await call.message.answer(buyer_msg, parse_mode=ParseMode.HTML)

    try:
        await bot.send_message(
            OWNER_ID,
            "🏪 <b>طلب شراء في سوق الأعضاء</b>\n"
            f"📦 العرض #{lid}: <b>{html.escape(str(it['title']))}</b> ({price_disp})\n"
            f"🛒 المشتري: {buyer_mention}\n"
            f"👤 البائع: <code>{seller_id}</code> ({html.escape(contact_display)})\n"
            f"💰 الرسوم المخصومة: <code>{buy_fee}</code> نقطة",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass

    await call.answer("✅ تم خصم الرسوم وإرسال معلومات التواصل للطرفين!", show_alert=True)


# ================= الدعم وحول البوت =================
@router.message(F.text == "📞 التواصل مع الدعم")
async def msg_support(message: Message) -> None:
    sup = await db.get_setting("support_username", "")
    if sup:
        await message.answer(f"📞 للتواصل مع الدعم الفني: @{html.escape(sup)}", parse_mode=ParseMode.HTML)
    else:
        await message.answer(f"📞 معرف المالك للدعم: <code>{OWNER_ID}</code>", parse_mode=ParseMode.HTML)


@router.message(F.text == "ℹ️ حول البوت")
async def msg_about(message: Message) -> None:
    await message.answer(
        "ℹ️ <b>NOVA STORE</b>\n"
        "متجر متكامل بنظام النقاط (تسليم يدوي)، يدعم المهام، الإحالات، شراء النقاط، وسوق الأعضاء.",
        parse_mode=ParseMode.HTML,
    )


# ================= لوحة التحكم الكاملة =================
async def ensure_staff(call: CallbackQuery) -> bool:
    if not call.from_user:
        return False
    perms = await db.get_admin_perms(call.from_user.id)
    if not perms:
        await call.answer("⛔ هذه الميزة مخصصة للمالك فقط.", show_alert=True)
        return False
    return True


@router.message(F.text == "🛠️ لوحة التحكم")
async def msg_admin_panel(message: Message, perms: Optional[dict[str, bool]] = None) -> None:
    if perms is None and message.from_user:
        perms = await db.get_admin_perms(message.from_user.id)
    if not perms:
        await message.answer("⛔ هذه اللوحة مخصصة للمالك فقط.")
        return
    await message.answer("🛠️ <b>لوحة تحكم NOVA STORE:</b>", reply_markup=admin_panel_kb(), parse_mode=ParseMode.HTML)


# ---------- إدارة سوق الأعضاء من لوحة التحكم ----------
async def render_market_admin_menu(bot: Bot, chat_id: int) -> None:
    list_fee, buy_fee = await get_market_fees()
    pending_cnt = await db.fetch_one("SELECT COUNT(*) AS c FROM member_listings WHERE status = 'pending'")
    approved_cnt = await db.fetch_one("SELECT COUNT(*) AS c FROM member_listings WHERE status = 'approved'")
    txt = (
        "🏪 <b>إدارة سوق الأعضاء:</b>\n\n"
        f"• رسوم نشر العرض للأعضاء: <code>{list_fee}</code> نقطة (يمكن جعلها 0 أو 1 أو 2 أو 3 أو أي رقم)\n"
        f"• رسوم شراء العرض على المشتري: <code>{buy_fee}</code> نقطة\n"
        f"• عروض بانتظار المراجعة: <code>{pending_cnt['c'] if pending_cnt else 0}</code>\n"
        f"• عروض منشورة حالياً: <code>{approved_cnt['c'] if approved_cnt else 0}</code>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ تحديد رسوم النشر (0، 1، 2، 3...)", callback_data="mkt_cfg:list_fee")],
            [InlineKeyboardButton(text="✏️ تحديد رسوم الشراء (افتراضي 3ن)", callback_data="mkt_cfg:buy_fee")],
            [InlineKeyboardButton(text="📋 مراجعة العروض المعلقة", callback_data="adm:mkt_pending")],
            [InlineKeyboardButton(text="🗑️ إدارة وحذف العروض", callback_data="adm:mkt_manage")],
        ]
    )
    await bot.send_message(chat_id, txt, reply_markup=kb, parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "adm:mkt_panel")
async def adm_mkt_panel(call: CallbackQuery, bot: Bot) -> None:
    if not await ensure_staff(call):
        return
    if call.message:
        await render_market_admin_menu(bot, call.message.chat.id)
    await call.answer()


@router.callback_query(F.data == "mkt_cfg:list_fee")
async def mkt_cfg_list_fee_ask(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    await state.clear()
    await state.set_state(Form.mkt_cfg_list_fee)
    if call.message:
        await call.message.answer(
            "✏️ أرسل <b>رسوم نشر العرض في سوق الأعضاء بالنقاط</b> (رقم 0 أو أكبر، مثال: <code>0</code> أو <code>1</code> أو <code>2</code> أو <code>3</code>):",
            parse_mode=ParseMode.HTML,
        )
    await call.answer()


@router.message(Form.mkt_cfg_list_fee)
async def mkt_cfg_list_fee_save(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("❌ أرسل رقماً صحيحاً (0 أو أكبر).")
        return
    await state.clear()
    await db.set_setting("member_market_list_fee", str(int(raw)))
    await message.answer(f"✅ تم تحديد رسوم نشر العرض في سوق الأعضاء إلى <code>{int(raw)}</code> نقطة.", parse_mode=ParseMode.HTML)
    await render_market_admin_menu(bot, message.chat.id)


@router.callback_query(F.data == "mkt_cfg:buy_fee")
async def mkt_cfg_buy_fee_ask(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    await state.clear()
    await state.set_state(Form.mkt_cfg_buy_fee)
    if call.message:
        await call.message.answer(
            "✏️ أرسل <b>رسوم شراء العرض من سوق الأعضاء بالنقاط</b> (رقم 0 أو أكبر، الافتراضي <code>3</code>):",
            parse_mode=ParseMode.HTML,
        )
    await call.answer()


@router.message(Form.mkt_cfg_buy_fee)
async def mkt_cfg_buy_fee_save(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("❌ أرسل رقماً صحيحاً (0 أو أكبر).")
        return
    await state.clear()
    await db.set_setting("member_market_buy_fee", str(int(raw)))
    await message.answer(f"✅ تم تحديد رسوم شراء العرض في سوق الأعضاء إلى <code>{int(raw)}</code> نقطة.", parse_mode=ParseMode.HTML)
    await render_market_admin_menu(bot, message.chat.id)


@router.callback_query(F.data == "adm:mkt_pending")
async def adm_mkt_pending(call: CallbackQuery, bot: Bot) -> None:
    if not await ensure_staff(call) or not call.message:
        return
    items = await db.fetch_all("SELECT * FROM member_listings WHERE status = 'pending' ORDER BY id ASC LIMIT 10")
    if not items:
        await call.answer("لا توجد عروض معلقة حالياً.", show_alert=True)
        return
    for it in items:
        lid = int(it["id"])
        cap = (
            f"🏪 <b>عرض معلق #{lid}</b>\n"
            f"👤 البائع: <code>{it['seller_id']}</code>\n"
            f"📦 العنوان: <b>{html.escape(str(it['title']))}</b>\n"
            f"📝 الوصف: {html.escape(str(it['description'] or '-'))}\n"
            f"💵 السعر: <b>{html.escape(str(it.get('price_text') or '-'))}</b>\n"
            f"📩 التواصل: <code>{html.escape(str(it.get('contact_info') or '-'))}</code>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🟩 قبول العرض", callback_data=f"mkt_dec:{lid}:approved"),
                    InlineKeyboardButton(text="🟥 رفض العرض", callback_data=f"mkt_dec:{lid}:rejected"),
                ]
            ]
        )
        if it.get("photo_file_id"):
            await bot.send_photo(call.message.chat.id, it["photo_file_id"], caption=cap, reply_markup=kb, parse_mode=ParseMode.HTML)
        else:
            await bot.send_message(call.message.chat.id, cap, reply_markup=kb, parse_mode=ParseMode.HTML)
    await call.answer()


@router.callback_query(F.data == "adm:mkt_manage")
async def adm_mkt_manage(call: CallbackQuery) -> None:
    if not await ensure_staff(call) or not call.message:
        return
    items = await db.fetch_all("SELECT id, title, price_text, status FROM member_listings ORDER BY id DESC LIMIT 20")
    if not items:
        await call.answer("لا توجد عروض في سوق الأعضاء حالياً.", show_alert=True)
        return
    rows = [
        [
            InlineKeyboardButton(
                text=f"#{it['id']} {it['title']} ({it.get('price_text') or '-'} | {it['status']})",
                callback_data=f"mkt_view:{it['id']}",
            ),
            InlineKeyboardButton(text="🗑️ حذف", callback_data=f"mkt_del:{it['id']}"),
        ]
        for it in items
    ]
    await call.message.answer(
        "🗑️ <b>إدارة وحذف عروض سوق الأعضاء:</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


# ---------- إدارة النقاط وأسعارها وحساب الشراء ----------
async def render_points_config_menu(bot: Bot, chat_id: int) -> None:
    contact_label, _, _ = await get_buy_points_contact_info(bot)
    gp_pts = await db.get_setting("google_play_points", "100")
    gp_prc = await db.get_setting("google_play_price", "1$")
    gp_lnk = (await db.get_setting("google_play_link", "")).strip() or "غير محدد"

    fl_pts = await db.get_setting("flexy_points", "100")
    fl_prc = await db.get_setting("flexy_price", "200 دج")

    pp_pts = await db.get_setting("paypal_points", "100")
    pp_prc = await db.get_setting("paypal_price", "1$")

    bn_pts = await db.get_setting("binance_points", "100")
    bn_prc = await db.get_setting("binance_price", "1 USDT")

    st_pts = await db.get_setting("stars_points", "100")
    st_prc = await db.get_setting("stars_price", "50 نجمة")

    txt = (
        "💎 <b>إدارة النقاط وأسعار بيعها:</b>\n\n"
        f"📩 <b>حساب التواصل للشراء:</b> {contact_label}\n"
        f"1️⃣ <b>دولار قوقل بلاي:</b> <code>{html.escape(gp_pts)}</code> نقطة | السعر: <b>{html.escape(gp_prc)}</b> | الرابط: <code>{html.escape(gp_lnk)}</code>\n"
        f"2️⃣ <b>فليكسي:</b> <code>{html.escape(fl_pts)}</code> نقطة | السعر: <b>{html.escape(fl_prc)}</b>\n"
        f"3️⃣ <b>دولار بيبات:</b> <code>{html.escape(pp_pts)}</code> نقطة | السعر: <b>{html.escape(pp_prc)}</b>\n"
        f"4️⃣ <b>دولار بينانس:</b> <code>{html.escape(bn_pts)}</code> نقطة | السعر: <b>{html.escape(bn_prc)}</b>\n"
        f"5️⃣ <b>نجوم تلغرام:</b> <code>{html.escape(st_pts)}</code> نقطة | السعر: <b>{html.escape(st_prc)}</b>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="👤 تحديد/تغيير حساب الشراء", callback_data="pts_cfg:contact")],
            [
                InlineKeyboardButton(text="1️⃣ تعديل قوقل بلاي", callback_data="pts_cfg:edit:google_play"),
                InlineKeyboardButton(text="🔗 رابط قوقل بلاي", callback_data="pts_cfg:gp_link"),
            ],
            [
                InlineKeyboardButton(text="2️⃣ تعديل فليكسي", callback_data="pts_cfg:edit:flexy"),
                InlineKeyboardButton(text="3️⃣ تعديل بيبات", callback_data="pts_cfg:edit:paypal"),
            ],
            [
                InlineKeyboardButton(text="4️⃣ تعديل بينانس", callback_data="pts_cfg:edit:binance"),
                InlineKeyboardButton(text="5️⃣ تعديل نجوم تلغرام", callback_data="pts_cfg:edit:stars"),
            ],
        ]
    )
    await bot.send_message(chat_id, txt, reply_markup=kb, parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "adm:pts_cfg")
async def adm_pts_cfg_menu(call: CallbackQuery, bot: Bot) -> None:
    if not await ensure_staff(call):
        return
    if call.message:
        await render_points_config_menu(bot, call.message.chat.id)
    await call.answer()


@router.callback_query(F.data == "pts_cfg:contact")
async def pts_cfg_set_contact_ask(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    await state.clear()
    await state.set_state(Form.pts_cfg_contact)
    if call.message:
        await call.message.answer(
            "👤 أرسل <b>معرف الحساب</b> (مثال: <code>@username</code> أو <code>USER_ID</code>) الذي سيتواصل معه الأعضاء للشراء، أو أرسل <code>مالك</code> لاعتماد حساب المالك تلقائياً:",
            parse_mode=ParseMode.HTML,
        )
    await call.answer()


@router.message(Form.pts_cfg_contact)
async def pts_cfg_set_contact_save(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("❌ أرسل معرف حساب أو اكتب <code>مالك</code>.", parse_mode=ParseMode.HTML)
        return
    await state.clear()
    val = "" if raw.lower() in ("مالك", "owner", "-") else raw.lstrip("@")
    await db.set_setting("points_buy_contact", val)
    await message.answer("✅ تم تحديث حساب التواصل للشراء.")
    await render_points_config_menu(bot, message.chat.id)


@router.callback_query(F.data.startswith("pts_cfg:edit:"))
async def pts_cfg_edit_method_ask(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call) or not call.data:
        return
    m_key = call.data.split(":", 2)[2]
    meta = PAYMENT_METHODS_META.get(m_key)
    if not meta:
        await call.answer("غير متاح.", show_alert=True)
        return
    await state.clear()
    await state.update_data(edit_pay_key=m_key, edit_pay_title=meta[0])
    await state.set_state(Form.pts_cfg_method_points)
    if call.message:
        await call.message.answer(
            f"💎 تعديل <b>{html.escape(meta[0])}</b>\nأرسل أولاً <b>عدد النقاط</b> (رقم صحيح أكبر من 0):",
            parse_mode=ParseMode.HTML,
        )
    await call.answer()


@router.message(Form.pts_cfg_method_points)
async def pts_cfg_method_points_save(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("❌ أرسل رقماً صحيحاً أكبر من 0 لعدد النقاط.")
        return
    await state.update_data(edit_pay_points=int(raw))
    await state.set_state(Form.pts_cfg_method_price)
    await message.answer("💵 الآن أرسل <b>سعر البيع</b> (مثال: <code>1$</code> أو <code>500 دج</code> أو <code>25 نجمة</code>):", parse_mode=ParseMode.HTML)


@router.message(Form.pts_cfg_method_price)
async def pts_cfg_method_price_save(message: Message, state: FSMContext, bot: Bot) -> None:
    price_txt = (message.text or "").strip()
    if not price_txt:
        await message.answer("❌ أرسل السعر.")
        return
    d = await state.get_data()
    await state.clear()
    m_key = str(d.get("edit_pay_key") or "")
    meta = PAYMENT_METHODS_META.get(m_key)
    if not meta:
        await message.answer("❌ تعذر حفظ الإعداد.")
        return
    _, pts_col, prc_col = meta
    pts_val = int(d.get("edit_pay_points") or 100)
    await db.set_setting(pts_col, str(pts_val))
    await db.set_setting(prc_col, price_txt)
    await message.answer(
        f"✅ تم حفظ <b>{html.escape(meta[0])}</b>: <code>{pts_val}</code> نقطة مقابل <b>{html.escape(price_txt)}</b>.",
        parse_mode=ParseMode.HTML,
    )
    await render_points_config_menu(bot, message.chat.id)


@router.callback_query(F.data == "pts_cfg:gp_link")
async def pts_cfg_gp_link_ask(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    await state.clear()
    await state.set_state(Form.pts_cfg_gp_link)
    if call.message:
        await call.message.answer(
            "🔗 أرسل <b>رابط الدفع الخاص بقوقل بلاي</b> (أو أرسل <code>-</code> لحذفه):",
            parse_mode=ParseMode.HTML,
        )
    await call.answer()


@router.message(Form.pts_cfg_gp_link)
async def pts_cfg_gp_link_save(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("❌ أرسل الرابط أو <code>-</code>.", parse_mode=ParseMode.HTML)
        return
    await state.clear()
    val = "" if raw == "-" else raw
    await db.set_setting("google_play_link", val)
    await message.answer("✅ تم تحديث رابط دفع قوقل بلاي.")
    await render_points_config_menu(bot, message.chat.id)


# ---------- الأقسام والمنتجات ----------
@router.callback_query(F.data == "adm:cat_add")
async def adm_cat_add(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    if call.message:
        await state.set_state(Form.adm_cat_add)
        await call.message.answer("➕ أرسل اسم القسم الجديد:")
    await call.answer()


@router.message(Form.adm_cat_add)
async def adm_cat_add_save(message: Message, state: FSMContext) -> None:
    await state.clear()
    name = (message.text or "").strip()
    if not name:
        await message.answer("❌ اسم القسم فارغ.")
        return
    try:
        cid = await db.execute_write(
            "INSERT INTO categories (name, is_active, created_at) VALUES (?, 1, ?)", (name, utc_now())
        )
        await message.answer(f"✅ تمت إضافة القسم <b>{html.escape(name)}</b> (رقم <code>#{cid}</code>).", parse_mode=ParseMode.HTML)
    except sqlite3.IntegrityError:
        await message.answer("❌ القسم موجود مسبقاً.")


@router.callback_query(F.data == "adm:cat_list")
async def adm_cat_list(call: CallbackQuery) -> None:
    if not await ensure_staff(call) or not call.message:
        return
    cats = await db.fetch_all("SELECT * FROM categories ORDER BY id ASC")
    if not cats:
        await call.answer("لا توجد أقسام.", show_alert=True)
        return
    rows = [
        [
            InlineKeyboardButton(text=f"{'🟢' if c['is_active'] else '🔴'} {c['name']}", callback_data=f"acat_t:{c['id']}"),
            InlineKeyboardButton(text="✏️ تعديل", callback_data=f"acat_r:{c['id']}"),
            InlineKeyboardButton(text="🗑️ حذف", callback_data=f"acat_d:{c['id']}"),
        ]
        for c in cats
    ]
    await call.message.answer("📂 <b>إدارة الأقسام:</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=ParseMode.HTML)
    await call.answer()


@router.callback_query(F.data.startswith("acat_t:"))
async def acat_toggle(call: CallbackQuery) -> None:
    if not await ensure_staff(call) or not call.data:
        return
    cid = int(call.data.split(":")[1])
    c = await db.fetch_one("SELECT is_active FROM categories WHERE id = ?", (cid,))
    if c:
        await db.execute_write("UPDATE categories SET is_active = ? WHERE id = ?", (0 if c["is_active"] else 1, cid))
    await call.answer("تم تبديل حالة القسم.")


@router.callback_query(F.data.startswith("acat_r:"))
async def acat_rename_ask(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call) or not call.message or not call.data:
        return
    cid = int(call.data.split(":")[1])
    await state.update_data(edit_cat_id=cid)
    await state.set_state(Form.adm_cat_rename)
    await call.message.answer("✏️ أرسل الاسم الجديد للقسم:")
    await call.answer()


@router.message(Form.adm_cat_rename)
async def acat_rename_save(message: Message, state: FSMContext) -> None:
    d = await state.get_data()
    await state.clear()
    new_name = (message.text or "").strip()
    if new_name and d.get("edit_cat_id"):
        await db.execute_write("UPDATE categories SET name = ? WHERE id = ?", (new_name, int(d["edit_cat_id"])))
        await message.answer("✅ تم تعديل اسم القسم.")
    else:
        await message.answer("❌ إدخال غير صالح.")


@router.callback_query(F.data.startswith("acat_d:"))
async def acat_delete(call: CallbackQuery) -> None:
    if not await ensure_staff(call) or not call.data:
        return
    cid = int(call.data.split(":")[1])
    await db.execute_write("DELETE FROM categories WHERE id = ?", (cid,))
    await call.answer("تم حذف القسم.", show_alert=True)


# ---------- إضافة منتج (بدون مخزون، تسليم يدوي فقط) ----------
@router.callback_query(F.data == "adm:prod_add")
async def adm_prod_add_start(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call) or not call.message:
        return
    cats = await db.fetch_all("SELECT id, name FROM categories ORDER BY id ASC")
    if not cats:
        await call.message.answer("❌ لا توجد أقسام بعد. أضف قسماً أولاً من زر (➕ إضافة قسم).")
        await call.answer()
        return

    await state.clear()
    await state.set_state(Form.wiz_cat)
    rows = [
        [InlineKeyboardButton(text=f"📂 {c['name']} (#{c['id']})", callback_data=f"wiz_cat:{c['id']}")]
        for c in cats
    ]
    await call.message.answer(
        "📂 <b>اختر القسم الذي تريد إضافة المنتج إليه:</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


@router.callback_query(Form.wiz_cat, F.data.startswith("wiz_cat:"))
async def wiz_choose_cat(call: CallbackQuery, state: FSMContext) -> None:
    if not call.message or not call.data:
        return
    cid = int(call.data.split(":")[1])
    cat = await db.fetch_one("SELECT name FROM categories WHERE id = ?", (cid,))
    if not cat:
        await call.answer("القسم غير موجود.", show_alert=True)
        return
    await state.update_data(cat_id=cid, cat_name=str(cat["name"]))
    await state.set_state(Form.wiz_name)
    await call.message.answer(
        f"✅ القسم المختار: <b>{html.escape(str(cat['name']))}</b>\n\n"
        "📝 الآن أرسل <b>اسم المنتج</b>:",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


@router.message(Form.wiz_name)
async def wiz_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not name:
        await message.answer("❌ أرسل اسماً صحيحاً للمنتج.")
        return
    await state.update_data(prod_name=name)
    await state.set_state(Form.wiz_desc)
    await message.answer(
        "📄 أرسل <b>وصف المنتج</b> (أو أرسل <code>-</code> لترك الوصف فارغاً):",
        parse_mode=ParseMode.HTML,
    )


@router.message(Form.wiz_desc)
async def wiz_desc(message: Message, state: FSMContext) -> None:
    raw_txt = (message.text or "").strip()
    desc = "" if raw_txt == "-" else raw_txt
    await state.update_data(prod_desc=desc)
    await state.set_state(Form.wiz_photo)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⏭️ تخطي إضافة الصورة", callback_data="wiz_skip_photo")]])
    await message.answer(
        "🖼️ أرسل <b>صورة المنتج</b> لكي يراها المشتري بوضوح، أو اضغط <b>تخطي إضافة الصورة</b>:",
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
    )


@router.message(Form.wiz_photo, F.photo)
async def wiz_photo_received(message: Message, state: FSMContext) -> None:
    photo_id = message.photo[-1].file_id if message.photo else None
    await state.update_data(prod_photo=photo_id)
    await state.set_state(Form.wiz_price)
    await message.answer("✅ تم حفظ الصورة.\n💰 أرسل <b>سعر المنتج بالنقاط</b> (رقم صحيح أكبر من 0):", parse_mode=ParseMode.HTML)


@router.callback_query(Form.wiz_photo, F.data == "wiz_skip_photo")
async def wiz_skip_photo(call: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(prod_photo=None)
    await state.set_state(Form.wiz_price)
    if call.message:
        await call.message.answer("⏭️ تم تخطي الصورة.\n💰 أرسل <b>سعر المنتج بالنقاط</b> (رقم صحيح أكبر من 0):", parse_mode=ParseMode.HTML)
    await call.answer()


@router.message(Form.wiz_price)
async def wiz_price(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("❌ أرسل رقماً صحيحاً أكبر من 0 للسعر.")
        return
    await state.update_data(prod_price=int(raw))
    await state.set_state(Form.wiz_contact)
    await message.answer(
        "📩 أرسل <b>حساب التواصل الخاص بهذا المنتج</b> للتسليم اليدوي (مثال: <code>@NIRKAGE</code> أو <code>-</code> لتركه فارغاً):",
        parse_mode=ParseMode.HTML,
    )


@router.message(Form.wiz_contact)
async def wiz_contact(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    contact = None if raw in ("", "-") else raw.lstrip("@")
    d = await state.get_data()
    await state.clear()

    pid = await db.execute_write(
        """
        INSERT INTO products (
            category_id, name, description, photo_file_id, price_points,
            delivery_type, contact_username, is_featured, is_active,
            sold_count, created_at
        )
        VALUES (?, ?, ?, ?, ?, 'manual', ?, 0, 1, 0, ?)
        """,
        (
            int(d["cat_id"]),
            str(d["prod_name"]),
            str(d.get("prod_desc", "")),
            d.get("prod_photo"),
            int(d["prod_price"]),
            contact,
            utc_now(),
        ),
    )
    pub_res = await publish_new_product_ad(bot, pid)
    if pub_res.get("no_active"):
        ad_status = "⚠️ لا توجد قناة إعلانات مفعّلة حالياً (أضف قناة من «📣 إدارة قنوات الإعلانات»)."
    elif pub_res.get("failed"):
        errs = "\n".join(f"• {html.escape(x)}" for x in pub_res["failed"])
        ad_status = f"⚠️ تم النشر في {pub_res['ok']}/{pub_res['total']} قناة، وتعذر النشر في:\n{errs}"
    else:
        ad_status = f"📣 تم نشر المنتج في قناة الإعلانات ({pub_res['ok']}/{pub_res['total']}) ✅"

    has_photo = "نعم 🖼️" if d.get("prod_photo") else "بدون صورة"
    await message.answer(
        f"✅ <b>تمت إضافة المنتج بنجاح!</b>\n"
        f"🆔 رقم المنتج: <code>#{pid}</code>\n"
        f"📂 القسم: <b>{html.escape(str(d.get('cat_name', '')))}</b>\n"
        f"📦 الاسم: <b>{html.escape(str(d['prod_name']))}</b>\n"
        f"🖼️ الصورة: {has_photo}\n"
        f"💰 السعر: <code>{d['prod_price']}</code> نقطة\n"
        f"🚚 التسليم: يدوي\n\n"
        f"{ad_status}",
        parse_mode=ParseMode.HTML,
    )


# ---------- إنشاء كود نقاط خطوة بخطوة ----------
@router.callback_query(F.data == "adm:promo_add")
async def adm_promo_add_start(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    await state.clear()
    await state.set_state(Form.promo_wiz_points)
    if call.message:
        await call.message.answer("💰 أرسل <b>عدد النقاط</b> لكل استخدام للكود:", parse_mode=ParseMode.HTML)
    await call.answer()


@router.message(Form.promo_wiz_points)
async def promo_wiz_points_step(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("❌ أرسل رقماً صحيحاً أكبر من 0 لعدد النقاط.")
        return
    await state.update_data(promo_points=int(raw))
    await state.set_state(Form.promo_wiz_users)
    await message.answer("👥 أرسل <b>عدد المستخدمين</b> (الحد الأقصى لعدد مرات استخدام الكود):", parse_mode=ParseMode.HTML)


@router.message(Form.promo_wiz_users)
async def promo_wiz_users_step(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("❌ أرسل رقماً صحيحاً أكبر من 0 لعدد المستخدمين.")
        return
    await state.update_data(promo_max_uses=int(raw))
    await state.set_state(Form.promo_wiz_code)
    await message.answer(
        "🎫 أرسل <b>الكود</b> الذي تريد إنشاؤه، أو اكتب <code>تخطي</code> ليقوم البوت بإنشاء كود تلقائياً:",
        parse_mode=ParseMode.HTML,
    )


@router.message(Form.promo_wiz_code)
async def promo_wiz_code_step(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("❌ أرسل اسماً للكود أو اكتب <code>تخطي</code>.", parse_mode=ParseMode.HTML)
        return

    d = await state.get_data()
    await state.clear()

    points = int(d["promo_points"])
    max_uses = int(d["promo_max_uses"])

    if raw in ("تخطي", "skip", "SKIP"):
        while True:
            code = generate_random_code(8)
            ex = await db.fetch_one("SELECT id FROM promo_codes WHERE code = ?", (code,))
            if not ex:
                break
    else:
        code = "".join(raw.upper().split())

    await db.execute_write(
        "INSERT OR REPLACE INTO promo_codes (code, points, max_uses, used_count, expires_at, is_active, created_at) "
        "VALUES (?, ?, ?, 0, NULL, 1, ?)",
        (code, points, max_uses, utc_now()),
    )
    await message.answer(
        f"✅ <b>تم إنشاء كود النقاط بنجاح!</b>\n"
        f"🎫 الكود: <code>{html.escape(code)}</code>\n"
        f"💰 النقاط: <code>{points}</code> نقطة\n"
        f"👥 عدد المستخدمين: <code>{max_uses}</code>",
        parse_mode=ParseMode.HTML,
    )


# ---------- بقية لوحة التحكم ----------
@router.callback_query(F.data == "adm:prod_list")
async def adm_prod_list(call: CallbackQuery) -> None:
    if not await ensure_staff(call) or not call.message:
        return
    prods = await db.fetch_all("SELECT id, name, price_points, is_active, is_featured FROM products ORDER BY id DESC LIMIT 20")
    if not prods:
        await call.answer("لا توجد منتجات.", show_alert=True)
        return
    rows = [
        [
            InlineKeyboardButton(
                text=f"{'🟢' if p['is_active'] else '🔴'} {p['name']} ({p['price_points']}ن)",
                callback_data=f"aprod_t:{p['id']}",
            ),
            InlineKeyboardButton(text="⭐", callback_data=f"aprod_f:{p['id']}"),
            InlineKeyboardButton(text="🗑️", callback_data=f"aprod_d:{p['id']}"),
        ]
        for p in prods
    ]
    await call.message.answer(
        "📦 <b>إدارة المنتجات (تفعيل/إيقاف | تمييز ⭐ | حذف 🗑️):</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


@router.callback_query(F.data.startswith("aprod_t:"))
async def aprod_toggle(call: CallbackQuery) -> None:
    if not await ensure_staff(call) or not call.data:
        return
    pid = int(call.data.split(":")[1])
    p = await db.fetch_one("SELECT is_active FROM products WHERE id = ?", (pid,))
    if p:
        await db.execute_write("UPDATE products SET is_active = ? WHERE id = ?", (0 if p["is_active"] else 1, pid))
    await call.answer("تم تبديل حالة المنتج.")


@router.callback_query(F.data.startswith("aprod_f:"))
async def aprod_featured(call: CallbackQuery) -> None:
    if not await ensure_staff(call) or not call.data:
        return
    pid = int(call.data.split(":")[1])
    p = await db.fetch_one("SELECT is_featured FROM products WHERE id = ?", (pid,))
    if p:
        await db.execute_write("UPDATE products SET is_featured = ? WHERE id = ?", (0 if p["is_featured"] else 1, pid))
    await call.answer("تم تبديل حالة التمييز ⭐.")


@router.callback_query(F.data.startswith("aprod_d:"))
async def aprod_delete(call: CallbackQuery) -> None:
    if not await ensure_staff(call) or not call.data:
        return
    pid = int(call.data.split(":")[1])
    await db.execute_write("DELETE FROM products WHERE id = ?", (pid,))
    await call.answer("تم حذف المنتج.", show_alert=True)


@router.callback_query(F.data == "adm:orders")
async def adm_orders(call: CallbackQuery) -> None:
    if not await ensure_staff(call) or not call.message:
        return
    orders = await db.fetch_all("SELECT * FROM orders ORDER BY id DESC LIMIT 10")
    if not orders:
        await call.answer("لا توجد طلبات.", show_alert=True)
        return
    for o in orders:
        oid = int(o["id"])
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ مكتمل", callback_data=f"ord_st:{oid}:completed"),
                    InlineKeyboardButton(text="❌ ملغي واسترجاع", callback_data=f"ord_st:{oid}:cancelled"),
                ]
            ]
        )
        await call.message.answer(
            f"🧾 <b>طلب #{oid}</b> | مستخدم: <code>{o['user_id']}</code>\n"
            f"📦 {html.escape(str(o['product_name']))} (x{o['quantity']}) — <code>{o['total_points']}</code>ن\n"
            f"الحالة: <code>{html.escape(str(o['status']))}</code>",
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
        )
    await call.answer()


@router.callback_query(F.data.startswith("ord_st:"))
async def cb_order_status(call: CallbackQuery, bot: Bot) -> None:
    if not await ensure_staff(call) or not call.data:
        return
    _, oid_s, st = call.data.split(":")
    oid = int(oid_s)
    o = await db.fetch_one("SELECT user_id, product_name FROM orders WHERE id = ?", (oid,))
    ok, msg = await db.set_order_status(oid, st)
    if ok and o:
        try:
            ar_st = "مكتمل ✅" if st == "completed" else "ملغي وتم استرجاع النقاط ❌"
            await bot.send_message(
                int(o["user_id"]),
                f"🔔 تم تحديث حالة طلبك <code>#{oid}</code> ({html.escape(str(o['product_name']))}) إلى: <b>{ar_st}</b>",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
    await call.answer(msg, show_alert=True)


@router.callback_query(F.data == "adm:ban")
async def adm_ban(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    if call.message:
        await state.set_state(Form.adm_user_ban)
        await call.message.answer(
            "🚫 أرسل: <code>USER_ID ban_أو_unban</code>\nمثال: <code>123456789 ban</code>",
            parse_mode=ParseMode.HTML,
        )
    await call.answer()


@router.message(Form.adm_user_ban)
async def adm_ban_save(message: Message, state: FSMContext) -> None:
    await state.clear()
    p = (message.text or "").split()
    if len(p) != 2 or not p[0].isdigit() or p[1] not in ("ban", "unban"):
        await message.answer("❌ صيغة غير صحيحة.")
        return
    uid = int(p[0])
    if uid == OWNER_ID:
        await message.answer("❌ لا يمكن حظر المالك.")
        return
    await db.execute_write("UPDATE users SET is_banned = ? WHERE user_id = ?", (1 if p[1] == "ban" else 0, uid))
    await message.answer(f"✅ تم تنفيذ <code>{p[1]}</code> للمستخدم <code>{uid}</code>.", parse_mode=ParseMode.HTML)


# ---------- إضافة مهمة تمويل ----------
@router.callback_query(F.data == "adm:task_add")
async def adm_task_add(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    if call.message:
        await state.set_state(Form.adm_task_add)
        await call.message.answer(
            "🎁 أرسل رابط القناة أو معرفها مع النقاط والحد الأقصى:\n"
            "مثال: <code>https://t.me/channel 5 100</code>\n"
            "أو: <code>@channel 5 100</code>",
            parse_mode=ParseMode.HTML,
        )
    await call.answer()


@router.message(Form.adm_task_add)
async def adm_task_save(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("❌ أرسل رابط أو معرف القناة مع النقاط والحد الأقصى.")
        return

    chat_input = ""
    title = ""
    invite_link = ""
    reward = 0
    max_comp = 100

    if "|" in raw:
        p = [x.strip() for x in raw.split("|")]
        if len(p) == 5 and p[3].isdigit() and p[4].isdigit():
            info = await resolve_channel_info(bot, p[0])
            chat_input = info["chat_id"]
            title = p[1] or info["title"]
            invite_link = p[2] or info["invite_link"]
            reward = int(p[3])
            max_comp = int(p[4])
        elif len(p) == 3 and p[1].isdigit() and p[2].isdigit():
            info = await resolve_channel_info(bot, p[0])
            chat_input = info["chat_id"]
            title = info["title"]
            invite_link = info["invite_link"]
            reward = int(p[1])
            max_comp = int(p[2])
        else:
            await message.answer("❌ صيغة غير صحيحة. مثال: <code>https://t.me/channel 5 100</code>", parse_mode=ParseMode.HTML)
            return
    else:
        tokens = raw.split()
        if len(tokens) < 2 or not tokens[-2].isdigit() or not tokens[-1].isdigit():
            await message.answer("❌ صيغة غير صحيحة. مثال: <code>https://t.me/channel 5 100</code>", parse_mode=ParseMode.HTML)
            return
        reward = int(tokens[-2])
        max_comp = int(tokens[-1])
        info = await resolve_channel_info(bot, tokens[0])
        chat_input = info["chat_id"]
        title = info["title"]
        invite_link = info["invite_link"]

    if reward <= 0 or max_comp <= 0:
        await message.answer("❌ يجب أن تكون النقاط والحد الأقصى أكبر من صفر.")
        return

    await state.clear()
    await db.execute_write(
        "INSERT INTO tasks (chat_id, title, invite_link, reward_points, max_completions, completions_count, is_active, created_at) "
        "VALUES (?, ?, ?, ?, ?, 0, 1, ?)",
        (chat_input, title, invite_link, reward, max_comp, utc_now()),
    )
    admin_note = "✅ البوت مشرف في القناة." if info["bot_is_admin"] else "⚠️ تأكد من رفع البوت مشرفاً في القناة للتحقق التلقائي."
    await message.answer(
        f"✅ <b>تمت إضافة مهمة التمويل بنجاح!</b>\n"
        f"📢 القناة: <b>{html.escape(title)}</b>\n"
        f"🎁 المكافأة: <code>{reward}</code> نقطة | الحد: <code>{max_comp}</code>\n"
        f"{admin_note}",
        parse_mode=ParseMode.HTML,
    )


# ---------- إدارة قنوات ومجموعات الاشتراك الإجباري ----------
async def render_fsub_manage_menu(bot: Bot, chat_id: int) -> None:
    chs = await db.fetch_all("SELECT * FROM force_sub_channels ORDER BY id ASC")
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ إضافة قناة أو مجموعة اشتراك إجباري", callback_data="fsub_ui:add")]
    ]
    lines: list[str] = ["🔒 <b>إدارة قنوات ومجموعات الاشتراك الإجباري:</b>\n"]
    if not chs:
        lines.append("لا توجد قنوات أو مجموعات مضافة حالياً.")
    else:
        for ch in chs:
            cid = int(ch["id"])
            status_icon = "🟢" if ch["is_active"] else "🔴"
            lines.append(
                f"{status_icon} <b>{html.escape(str(ch['title']))}</b> — <code>{html.escape(str(ch['chat_id']))}</code>"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{status_icon} {'تعطيل' if ch['is_active'] else 'تفعيل'}",
                        callback_data=f"fsub_ui:toggle:{cid}",
                    ),
                    InlineKeyboardButton(
                        text="🗑️ حذف",
                        callback_data=f"fsub_ui:del:{cid}",
                    ),
                ]
            )
    await bot.send_message(
        chat_id,
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.in_({"adm:fsub_add", "adm:fsub_manage"}))
async def adm_fsub_manage(call: CallbackQuery, bot: Bot) -> None:
    if not await ensure_staff(call):
        return
    if call.message:
        await render_fsub_manage_menu(bot, call.message.chat.id)
    await call.answer()


@router.callback_query(F.data == "fsub_ui:add")
async def fsub_ui_add(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    if call.message:
        await state.set_state(Form.adm_fsub_add)
        await call.message.answer(
            "🔒 أرسل <b>رابط القناة أو المجموعة</b> أو <b>معرفها</b> أو <b>ID</b> (مثال: <code>https://t.me/channel</code> أو <code>@channel</code> أو <code>-100123456789</code>):",
            parse_mode=ParseMode.HTML,
        )
    await call.answer()


@router.callback_query(F.data.startswith("fsub_ui:toggle:"))
async def fsub_ui_toggle(call: CallbackQuery, bot: Bot) -> None:
    if not await ensure_staff(call) or not call.data or not call.message:
        return
    cid = int(call.data.split(":")[2])
    row = await db.fetch_one("SELECT is_active FROM force_sub_channels WHERE id = ?", (cid,))
    if row:
        await db.execute_write(
            "UPDATE force_sub_channels SET is_active = ? WHERE id = ?",
            (0 if row["is_active"] else 1, cid),
        )
    await render_fsub_manage_menu(bot, call.message.chat.id)
    await call.answer("تم تحديث الحالة.")


@router.callback_query(F.data.startswith("fsub_ui:del:"))
async def fsub_ui_delete(call: CallbackQuery, bot: Bot) -> None:
    if not await ensure_staff(call) or not call.data or not call.message:
        return
    cid = int(call.data.split(":")[2])
    await db.execute_write("DELETE FROM force_sub_channels WHERE id = ?", (cid,))
    await render_fsub_manage_menu(bot, call.message.chat.id)
    await call.answer("🗑️ تم حذف القناة/المجموعة من الاشتراك الإجباري.", show_alert=True)


@router.message(Form.adm_fsub_add)
async def adm_fsub_save(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("❌ أرسل رابط القناة أو المجموعة أو معرفها.")
        return

    if "|" in raw:
        p = [x.strip() for x in raw.split("|")]
        if len(p) == 3:
            info = await resolve_channel_info(bot, p[0])
            chat_id = info["chat_id"]
            title = p[1] or info["title"]
            invite_link = p[2] or info["invite_link"]
        else:
            await message.answer("❌ أرسل رابط القناة أو معرفها مباشرة (مثال: <code>https://t.me/channel</code>).", parse_mode=ParseMode.HTML)
            return
    else:
        info = await resolve_channel_info(bot, raw)
        chat_id = info["chat_id"]
        title = info["title"]
        invite_link = info["invite_link"]

    await state.clear()
    await db.execute_write(
        "INSERT INTO force_sub_channels (chat_id, title, invite_link, is_active, created_at) VALUES (?, ?, ?, 1, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title, invite_link = excluded.invite_link, is_active = 1",
        (chat_id, title, invite_link, utc_now()),
    )
    admin_note = "✅ البوت مشرف في القناة/المجموعة." if info["bot_is_admin"] else "⚠️ ارفع البوت مشرفاً في القناة/المجموعة لكي يعمل فحص الاشتراك بدقة."
    await message.answer(
        f"✅ <b>تمت إضافة قناة/مجموعة الاشتراك الإجباري!</b>\n"
        f"📢 العنوان: <b>{html.escape(title)}</b>\n"
        f"🆔 المعرف: <code>{html.escape(chat_id)}</code>\n"
        f"🔗 الرابط: {html.escape(invite_link)}\n"
        f"{admin_note}",
        parse_mode=ParseMode.HTML,
    )
    await render_fsub_manage_menu(bot, message.chat.id)


# ---------- إدارة قنوات الإعلانات ----------
async def render_ad_manage_menu(bot: Bot, chat_id: int) -> None:
    chs = await db.fetch_all("SELECT * FROM ad_channels ORDER BY id ASC")
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ إضافة قناة أو مجموعة إعلانات", callback_data="ad_ui:add")]
    ]
    lines: list[str] = ["📣 <b>إدارة قنوات الإعلانات:</b>\n"]
    if not chs:
        lines.append("لا توجد قنوات إعلانات مضافة حالياً.")
    else:
        for ch in chs:
            cid = int(ch["id"])
            status_icon = "🟢" if ch["is_active"] else "🔴"
            lines.append(
                f"{status_icon} <b>{html.escape(str(ch['title']))}</b> — <code>{html.escape(str(ch['chat_id']))}</code>"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{status_icon} {'تعطيل' if ch['is_active'] else 'تفعيل'}",
                        callback_data=f"ad_ui:toggle:{cid}",
                    ),
                    InlineKeyboardButton(
                        text="🗑️ حذف",
                        callback_data=f"ad_ui:del:{cid}",
                    ),
                ]
            )
    await bot.send_message(
        chat_id,
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.in_({"adm:ad_ch", "adm:ad_manage"}))
async def adm_ad_manage(call: CallbackQuery, bot: Bot) -> None:
    if not await ensure_staff(call):
        return
    if call.message:
        await render_ad_manage_menu(bot, call.message.chat.id)
    await call.answer()


@router.callback_query(F.data == "ad_ui:add")
async def ad_ui_add(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    if call.message:
        await state.set_state(Form.adm_ad_channel)
        await call.message.answer(
            "📣 أرسل <b>رابط قناة الإعلانات</b> أو <b>معرفها</b> أو <b>ID</b> لتفعيلها مباشرة (مثال: <code>https://t.me/channel</code> أو <code>@channel</code>):",
            parse_mode=ParseMode.HTML,
        )
    await call.answer()


@router.callback_query(F.data.startswith("ad_ui:toggle:"))
async def ad_ui_toggle(call: CallbackQuery, bot: Bot) -> None:
    if not await ensure_staff(call) or not call.data or not call.message:
        return
    cid = int(call.data.split(":")[2])
    row = await db.fetch_one("SELECT is_active FROM ad_channels WHERE id = ?", (cid,))
    if row:
        await db.execute_write(
            "UPDATE ad_channels SET is_active = ? WHERE id = ?",
            (0 if row["is_active"] else 1, cid),
        )
    await render_ad_manage_menu(bot, call.message.chat.id)
    await call.answer("تم تحديث الحالة.")


@router.callback_query(F.data.startswith("ad_ui:del:"))
async def ad_ui_delete(call: CallbackQuery, bot: Bot) -> None:
    if not await ensure_staff(call) or not call.data or not call.message:
        return
    cid = int(call.data.split(":")[2])
    await db.execute_write("DELETE FROM ad_channels WHERE id = ?", (cid,))
    await render_ad_manage_menu(bot, call.message.chat.id)
    await call.answer("🗑️ تم حذف قناة الإعلانات.", show_alert=True)


@router.message(Form.adm_ad_channel)
async def adm_ad_ch_save(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("❌ أرسل رابط القناة أو معرفها.")
        return

    if raw == "0":
        await state.clear()
        await db.execute_write("UPDATE ad_channels SET is_active = 0")
        await message.answer("✅ تم تعطيل جميع قنوات الإعلانات.")
        await render_ad_manage_menu(bot, message.chat.id)
        return

    parts = raw.split()
    enabled_flag = 1
    channel_raw = raw
    if len(parts) == 2 and parts[1] in ("0", "1"):
        channel_raw = parts[0]
        enabled_flag = int(parts[1])

    info = await resolve_channel_info(bot, channel_raw)
    await state.clear()
    await db.execute_write(
        "INSERT INTO ad_channels (chat_id, title, invite_link, is_active, created_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title, invite_link = excluded.invite_link, is_active = excluded.is_active",
        (info["chat_id"], info["title"], info["invite_link"], enabled_flag, utc_now()),
    )

    status_txt = "مفعل ✅" if enabled_flag == 1 else "معطل ⛔"
    admin_note = "✅ البوت مشرف في القناة." if info["bot_is_admin"] else "⚠️ تأكد من رفع البوت مشرفاً في القناة لكي يتمكن من نشر الإعلانات."
    await message.answer(
        f"✅ <b>تمت إضافة/تحديث قناة الإعلانات!</b>\n"
        f"📣 الحالة: <b>{status_txt}</b>\n"
        f"📢 القناة: <b>{html.escape(info['title'])}</b> (<code>{html.escape(info['chat_id'])}</code>)\n"
        f"{admin_note}",
        parse_mode=ParseMode.HTML,
    )
    await render_ad_manage_menu(bot, message.chat.id)


@router.callback_query(F.data == "adm:sup")
async def adm_sup(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    if call.message:
        await state.set_state(Form.adm_support)
        await call.message.answer("📞 أرسل معرف الدعم الفني بدون @ (أو - للمسح):")
    await call.answer()


@router.message(Form.adm_support)
async def adm_sup_save(message: Message, state: FSMContext) -> None:
    await state.clear()
    val = (message.text or "").strip().lstrip("@")
    await db.set_setting("support_username", "" if val == "-" else val)
    await message.answer("✅ تم تحديث حساب الدعم.")


@router.callback_query(F.data == "adm:ref_cfg")
async def adm_ref_cfg(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    if call.message:
        r_rew = await db.get_setting("referral_reward", "1")
        list_fee, buy_fee = await get_market_fees()
        await state.set_state(Form.adm_ref_cfg)
        await call.message.answer(
            f"👥 الحالي: مكافأة الإحالة = <code>{r_rew}</code> | رسوم نشر السوق = <code>{list_fee}</code> | رسوم شراء السوق = <code>{buy_fee}</code>\n"
            "أرسل: <code>مكافأة_الإحالة رسوم_نشر_السوق رسوم_شراء_السوق</code> (مثال: <code>2 1 3</code>)",
            parse_mode=ParseMode.HTML,
        )
    await call.answer()


@router.message(Form.adm_ref_cfg)
async def adm_ref_cfg_save(message: Message, state: FSMContext) -> None:
    await state.clear()
    p = (message.text or "").split()
    if len(p) == 3 and all(x.isdigit() for x in p):
        await db.set_setting("referral_reward", p[0])
        await db.set_setting("member_market_list_fee", p[1])
        await db.set_setting("member_market_buy_fee", p[2])
        await message.answer("✅ تم تحديث مكافأة الإحالة ورسوم نشر وشراء السوق.")
    elif len(p) == 2 and all(x.isdigit() for x in p):
        await db.set_setting("referral_reward", p[0])
        await db.set_setting("member_market_list_fee", p[1])
        await message.answer("✅ تم تحديث مكافأة الإحالة ورسوم نشر السوق.")
    else:
        await message.answer("❌ صيغة غير صحيحة. مثال: <code>2 1 3</code>", parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "adm:broadcast")
async def adm_broadcast(call: CallbackQuery, state: FSMContext) -> None:
    if not await ensure_staff(call):
        return
    if call.message:
        await state.set_state(Form.adm_broadcast)
        await call.message.answer("📢 أرسل نص أو صورة الإشعار الجماعي:")
    await call.answer()


@router.message(Form.adm_broadcast)
async def adm_broadcast_send(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    photo = message.photo[-1].file_id if message.photo else None
    txt = (message.caption if photo else message.text) or ""
    users = await db.fetch_all("SELECT user_id FROM users WHERE is_banned = 0")
    ok = fail = 0
    for u in users:
        uid = int(u["user_id"])
        try:
            if photo:
                await bot.send_photo(uid, photo, caption=txt or None, parse_mode=None)
            else:
                await bot.send_message(uid, txt, parse_mode=None)
            ok += 1
            await asyncio.sleep(0.05)
        except TelegramRetryAfter as e:
            await asyncio.sleep(float(e.retry_after) + 0.5)
            fail += 1
        except Exception:
            fail += 1
    await message.answer(
        f"📢 <b>اكتمل البث الجماعي</b>\n✅ نجح: <code>{ok}</code> | ❌ فشل: <code>{fail}</code>",
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data == "adm:maint")
async def adm_maint(call: CallbackQuery) -> None:
    if not await ensure_staff(call):
        return
    cur = await db.get_setting("maintenance_mode", "0")
    nxt = "0" if cur == "1" else "1"
    await db.set_setting("maintenance_mode", nxt)
    status_msg = "🛠️ <b>تم تفعيل وضع الصيانة</b> — أي مستخدم غير المالك سيظهر له أن البوت في وضع الصيانة حالياً." if nxt == "1" else "✅ <b>تم إيقاف وضع الصيانة</b> — البوت يعمل بشكل طبيعي."
    if call.message:
        try:
            await call.message.answer(status_msg, parse_mode=ParseMode.HTML)
        except Exception:
            pass
    await call.answer("تم تفعيل وضع الصيانة 🛠️" if nxt == "1" else "تم إيقاف وضع الصيانة ✅", show_alert=True)


@router.callback_query(F.data == "adm:stats")
async def adm_stats(call: CallbackQuery) -> None:
    if not await ensure_staff(call) or not call.message:
        return
    s = await db.get_stats()
    top = "\n".join(f"• {html.escape(str(x['name']))} (<code>{x['sold_count']}</code> مبيع)" for x in s["top"]) or "لا توجد مبيعات بعد."
    await call.message.answer(
        f"📊 <b>إحصائيات NOVA STORE</b>\n"
        f"👥 إجمالي المستخدمين: <code>{s['total_users']}</code>\n"
        f"🆕 جدد (24 ساعة): <code>{s['new_users']}</code> | نشطون: <code>{s['active_users']}</code>\n"
        f"📦 عدد المنتجات: <code>{s['total_products']}</code>\n"
        f"🧾 إجمالي الطلبات: <code>{s['total_orders']}</code>\n"
        f"   • مكتملة: <code>{s['completed_orders']}</code> | ملغاة: <code>{s['cancelled_orders']}</code>\n"
        f"💎 إجمالي النقاط المكتسبة: <code>{s['earned']}</code>\n"
        f"💸 إجمالي النقاط المصروفة: <code>{s['spent']}</code>\n"
        f"🔗 عدد الإحالات: <code>{s['refs']}</code>\n"
        f"🎫 استخدام الأكواد: <code>{s['promos']}</code>\n\n"
        f"🔥 <b>أكثر المنتجات مبيعاً:</b>\n{top}",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


# ================= التشغيل =================
async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN غير مضبوط.")
    await db.init()
    session = AiohttpSession(timeout=60.0)
    bot = Bot(
        BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.update.middleware(GateMiddleware())
    dp.include_router(router)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        logger.info("NOVA STORE started successfully.")
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
