import asyncio
import logging
import os
import random
import string
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiosqlite
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

load_dotenv()

# ==============================================================================
# 1. الإعدادات الأساسية عبر متغيرات البيئة (بدون أي قيم سرية افتراضية)
# ==============================================================================
def _require_env(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        raise ValueError(f"Missing required environment variable: {name}")
    return val


def _parse_optional_int(name: str, default: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got: {raw!r}") from exc


BOT_TOKEN: str = _require_env("BOT_TOKEN")
OWNER_ID: int = _parse_optional_int("OWNER_ID", 0)
if OWNER_ID <= 0:
    raise ValueError("Environment variable OWNER_ID must be a positive integer.")

STORE_CHANNEL_ID: int = _parse_optional_int("STORE_CHANNEL_ID", 0)
STORE_CHANNEL_URL: str = os.getenv("STORE_CHANNEL_URL", "").strip()
DB_PATH: str = os.getenv("DB_PATH", "nova_store.db").strip() or "nova_store.db"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def parse_utc(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def generate_order_code() -> str:
    suffix = "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
    return f"NS-{datetime.now(timezone.utc).strftime('%y%m%d')}-{suffix}"


async def safe_delete_message(message: Optional[Message]) -> None:
    if not message:
        return
    try:
        await message.delete()
    except Exception:
        pass


async def safe_edit_or_send(
    target: Message | CallbackQuery,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    answer_cb: bool = True,
) -> None:
    if isinstance(target, Message):
        await target.answer(text, reply_markup=reply_markup)
        return

    msg = target.message
    if msg:
        try:
            await msg.edit_text(text, reply_markup=reply_markup)
        except Exception:
            await safe_delete_message(msg)
            await msg.answer(text, reply_markup=reply_markup)
    if answer_cb:
        try:
            await target.answer()
        except Exception:
            pass


# ==============================================================================
# 2. قاعدة البيانات والعمليات الذرية (SQLite + Transactions + VIP + Reviews)
# ==============================================================================
class Database:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._write_lock = asyncio.Lock()

    async def connect(self) -> aiosqlite.Connection:
        parent_dir = os.path.dirname(os.path.abspath(self.db_path))
        if parent_dir and not os.path.exists(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)
        conn = await aiosqlite.connect(self.db_path, timeout=30.0)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.execute("PRAGMA synchronous = NORMAL;")
        return conn

    async def _ensure_column(self, conn: aiosqlite.Connection, table: str, column: str, ddl: str) -> None:
        cur = await conn.execute(f"PRAGMA table_info({table});")
        cols = {row["name"] for row in await cur.fetchall()}
        if column not in cols:
            await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl};")

    async def init_db(self) -> None:
        async with self._write_lock:
            async with await self.connect() as conn:
                await conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT,
                        full_name TEXT NOT NULL,
                        referred_by INTEGER,
                        referral_rewarded INTEGER NOT NULL DEFAULT 0,
                        is_verified INTEGER NOT NULL DEFAULT 0,
                        is_banned INTEGER NOT NULL DEFAULT 0,
                        is_vip INTEGER NOT NULL DEFAULT 0,
                        vip_expires_at TEXT,
                        last_daily_claim TEXT,
                        created_at TEXT NOT NULL,
                        last_active TEXT NOT NULL,
                        FOREIGN KEY (referred_by) REFERENCES users(user_id)
                    );

                    CREATE TABLE IF NOT EXISTS wallets (
                        user_id INTEGER PRIMARY KEY,
                        balance INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
                        updated_at TEXT NOT NULL,
                        FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS categories (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL UNIQUE,
                        sort_order INTEGER NOT NULL DEFAULT 0,
                        is_active INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS products (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        category_id INTEGER NOT NULL,
                        name TEXT NOT NULL,
                        description TEXT NOT NULL,
                        photo_file_id TEXT,
                        delivery_type TEXT NOT NULL CHECK (delivery_type IN ('auto', 'manual')),
                        manual_contact TEXT,
                        status TEXT NOT NULL DEFAULT 'available' CHECK (status IN ('available', 'unavailable', 'hidden')),
                        max_sales INTEGER,
                        sales_count INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS product_variants (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        product_id INTEGER NOT NULL,
                        title TEXT NOT NULL,
                        price_points INTEGER NOT NULL CHECK (price_points >= 0),
                        stock_qty INTEGER NOT NULL DEFAULT 0 CHECK (stock_qty >= 0),
                        is_active INTEGER NOT NULL DEFAULT 1,
                        FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS inventory_items (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        variant_id INTEGER NOT NULL,
                        secret_data TEXT NOT NULL,
                        is_sold INTEGER NOT NULL DEFAULT 0,
                        sold_to INTEGER,
                        order_code TEXT,
                        created_at TEXT NOT NULL,
                        sold_at TEXT,
                        FOREIGN KEY (variant_id) REFERENCES product_variants(id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS cart_items (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        product_id INTEGER NOT NULL,
                        variant_id INTEGER NOT NULL,
                        quantity INTEGER NOT NULL CHECK (quantity > 0),
                        added_at TEXT NOT NULL,
                        UNIQUE (user_id, variant_id),
                        FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE,
                        FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
                        FOREIGN KEY (variant_id) REFERENCES product_variants(id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS orders (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        order_code TEXT NOT NULL UNIQUE,
                        buyer_id INTEGER NOT NULL,
                        seller_id INTEGER,
                        marketplace_item_id INTEGER,
                        product_id INTEGER,
                        variant_id INTEGER,
                        item_label TEXT NOT NULL,
                        quantity INTEGER NOT NULL DEFAULT 1,
                        total_points INTEGER NOT NULL CHECK (total_points >= 0),
                        delivery_type TEXT NOT NULL CHECK (delivery_type IN ('auto', 'manual')),
                        delivery_payload TEXT,
                        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'completed', 'rejected', 'cancelled')),
                        idempotency_key TEXT UNIQUE,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        FOREIGN KEY (buyer_id) REFERENCES users(user_id)
                    );

                    CREATE TABLE IF NOT EXISTS product_reviews (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        product_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
                        comment TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        UNIQUE (product_id, user_id),
                        FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
                        FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS referrals (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        referrer_id INTEGER NOT NULL,
                        referred_id INTEGER NOT NULL UNIQUE,
                        reward_points INTEGER NOT NULL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'rewarded', 'blocked')),
                        created_at TEXT NOT NULL,
                        rewarded_at TEXT,
                        FOREIGN KEY (referrer_id) REFERENCES users(user_id),
                        FOREIGN KEY (referred_id) REFERENCES users(user_id)
                    );

                    CREATE TABLE IF NOT EXISTS tasks (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        title TEXT NOT NULL,
                        chat_id TEXT NOT NULL,
                        invite_link TEXT NOT NULL,
                        reward_points INTEGER NOT NULL CHECK (reward_points >= 0),
                        is_active INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS task_completions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        task_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        reward_points INTEGER NOT NULL,
                        completed_at TEXT NOT NULL,
                        UNIQUE (task_id, user_id),
                        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE,
                        FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS promo_codes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        code TEXT NOT NULL UNIQUE,
                        points INTEGER NOT NULL CHECK (points > 0),
                        max_uses INTEGER NOT NULL CHECK (max_uses > 0),
                        used_count INTEGER NOT NULL DEFAULT 0,
                        is_active INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS promo_redemptions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        promo_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        points_awarded INTEGER NOT NULL,
                        redeemed_at TEXT NOT NULL,
                        UNIQUE (promo_id, user_id),
                        FOREIGN KEY (promo_id) REFERENCES promo_codes(id) ON DELETE CASCADE,
                        FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS forced_channels (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        title TEXT NOT NULL,
                        chat_id TEXT NOT NULL UNIQUE,
                        invite_link TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS transactions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        tx_type TEXT NOT NULL,
                        amount INTEGER NOT NULL,
                        balance_after INTEGER NOT NULL,
                        reference_code TEXT,
                        description TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS marketplace_items (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        seller_id INTEGER NOT NULL,
                        title TEXT NOT NULL,
                        description TEXT NOT NULL,
                        price_points INTEGER NOT NULL CHECK (price_points > 0),
                        stock_qty INTEGER NOT NULL DEFAULT 1 CHECK (stock_qty >= 0),
                        delivery_info TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'sold')),
                        created_at TEXT NOT NULL,
                        reviewed_at TEXT,
                        FOREIGN KEY (seller_id) REFERENCES users(user_id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    """
                )
                await self._ensure_column(conn, "users", "is_vip", "INTEGER NOT NULL DEFAULT 0")
                await self._ensure_column(conn, "users", "vip_expires_at", "TEXT")
                await self._ensure_column(conn, "users", "last_daily_claim", "TEXT")

                default_settings = {
                    "maintenance_mode": "0",
                    "referral_reward": "50",
                    "marketplace_fee_pct": "5.0",
                    "daily_reward_points": "15",
                    "vip_price_points": "500",
                    "vip_discount_pct": "10.0",
                }
                for k, v in default_settings.items():
                    await conn.execute(
                        "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                        (k, v),
                    )
                await conn.commit()

    async def _get_setting_tx(self, conn: aiosqlite.Connection, key: str, default: str = "") -> str:
        cur = await conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = await cur.fetchone()
        return row["value"] if row else default

    async def get_setting(self, key: str, default: str = "") -> str:
        async with await self.connect() as conn:
            return await self._get_setting_tx(conn, key, default)

    async def set_setting(self, key: str, value: str) -> None:
        async with self._write_lock:
            async with await self.connect() as conn:
                await conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
                await conn.commit()

    async def is_user_vip(self, user_id: int) -> bool:
        if user_id == OWNER_ID:
            return True
        now_dt = datetime.now(timezone.utc)
        async with await self.connect() as conn:
            cur = await conn.execute(
                "SELECT is_vip, vip_expires_at FROM users WHERE user_id = ?",
                (user_id,),
            )
            row = await cur.fetchone()
            if not row or int(row["is_vip"]) != 1:
                return False
            exp = row["vip_expires_at"]
            if not exp:
                return True
            try:
                return parse_utc(exp) > now_dt
            except Exception:
                return True

    async def grant_vip(self, user_id: int, days: int = 30) -> bool:
        now_dt = datetime.now(timezone.utc)
        expires_str = (now_dt + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        async with self._write_lock:
            async with await self.connect() as conn:
                cur = await conn.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
                if not await cur.fetchone():
                    return False
                await conn.execute(
                    "UPDATE users SET is_vip = 1, vip_expires_at = ?, last_active = ? WHERE user_id = ?",
                    (expires_str, utc_now(), user_id),
                )
                await conn.commit()
                return True

    async def claim_daily_reward(self, user_id: int) -> tuple[bool, str, int]:
        now_dt = datetime.now(timezone.utc)
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        async with self._write_lock:
            async with await self.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE;")
                try:
                    u_cur = await conn.execute(
                        "SELECT is_vip, last_daily_claim FROM users WHERE user_id = ?",
                        (user_id,),
                    )
                    u_row = await u_cur.fetchone()
                    if not u_row:
                        await conn.execute("ROLLBACK;")
                        return False, "المستخدم غير مسجل.", 0

                    last_claim = u_row["last_daily_claim"]
                    if last_claim:
                        try:
                            elapsed = now_dt - parse_utc(last_claim)
                            if elapsed < timedelta(hours=24):
                                remaining = timedelta(hours=24) - elapsed
                                hours = int(remaining.total_seconds() // 3600)
                                mins = int((remaining.total_seconds() % 3600) // 60)
                                await conn.execute("ROLLBACK;")
                                return (
                                    False,
                                    f"⏳ لقد استلمت مكافأتك اليومية بالفعل. يمكنك المحاولة بعد <b>{hours}س و {mins}د</b>.",
                                    0,
                                )
                        except Exception:
                            pass

                    base_pts = int(await self._get_setting_tx(conn, "daily_reward_points", "15"))
                    is_vip = int(u_row["is_vip"]) == 1
                    reward_pts = base_pts * 2 if is_vip else base_pts

                    await conn.execute(
                        "UPDATE users SET last_daily_claim = ?, last_active = ? WHERE user_id = ?",
                        (now_str, now_str, user_id),
                    )
                    await conn.execute(
                        "INSERT OR IGNORE INTO wallets (user_id, balance, updated_at) VALUES (?, 0, ?)",
                        (user_id, now_str),
                    )
                    await conn.execute(
                        "UPDATE wallets SET balance = balance + ?, updated_at = ? WHERE user_id = ?",
                        (reward_pts, now_str, user_id),
                    )
                    b_cur = await conn.execute("SELECT balance FROM wallets WHERE user_id = ?", (user_id,))
                    new_bal = int((await b_cur.fetchone())["balance"])
                    await conn.execute(
                        """
                        INSERT INTO transactions (user_id, tx_type, amount, balance_after, reference_code, description, created_at)
                        VALUES (?, 'daily_reward', ?, ?, 'DAILY', ?, ?)
                        """,
                        (
                            user_id,
                            reward_pts,
                            new_bal,
                            "مكافأة يومية (مضاعفة VIP)" if is_vip else "مكافأة يومية",
                            now_str,
                        ),
                    )
                    await conn.execute("COMMIT;")
                    return True, f"🎁 تم إضافة <b>{reward_pts}</b> نقطة إلى رصيدك! رصيدك الحالي: <code>{new_bal}</code>", new_bal
                except Exception:
                    await conn.execute("ROLLBACK;")
                    raise

    async def ensure_user(
        self,
        user_id: int,
        username: Optional[str],
        full_name: str,
        referrer_id: Optional[int] = None,
    ) -> dict[str, Any]:
        now = utc_now()
        clean_ref = referrer_id if (referrer_id and referrer_id != user_id) else None
        async with self._write_lock:
            async with await self.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE;")
                try:
                    cur = await conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
                    existing = await cur.fetchone()
                    if not existing:
                        valid_ref: Optional[int] = None
                        if clean_ref is not None:
                            ref_cur = await conn.execute(
                                "SELECT user_id, is_banned FROM users WHERE user_id = ?",
                                (clean_ref,),
                            )
                            ref_row = await ref_cur.fetchone()
                            if ref_row and ref_row["is_banned"] == 0:
                                valid_ref = clean_ref

                        await conn.execute(
                            """
                            INSERT INTO users (user_id, username, full_name, referred_by, created_at, last_active)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (user_id, username, full_name, valid_ref, now, now),
                        )
                        await conn.execute(
                            "INSERT OR IGNORE INTO wallets (user_id, balance, updated_at) VALUES (?, 0, ?)",
                            (user_id, now),
                        )
                        if valid_ref is not None:
                            reward = int(await self._get_setting_tx(conn, "referral_reward", "50"))
                            await conn.execute(
                                """
                                INSERT OR IGNORE INTO referrals (referrer_id, referred_id, reward_points, status, created_at)
                                VALUES (?, ?, ?, 'pending', ?)
                                """,
                                (valid_ref, user_id, reward, now),
                            )
                    else:
                        await conn.execute(
                            """
                            UPDATE users
                            SET username = COALESCE(?, username),
                                full_name = ?,
                                last_active = ?
                            WHERE user_id = ?
                            """,
                            (username, full_name, now, user_id),
                        )
                        await conn.execute(
                            "INSERT OR IGNORE INTO wallets (user_id, balance, updated_at) VALUES (?, 0, ?)",
                            (user_id, now),
                        )

                    cur2 = await conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
                    user_row = await cur2.fetchone()
                    await conn.execute("COMMIT;")
                    return dict(user_row)
                except Exception:
                    await conn.execute("ROLLBACK;")
                    raise

    async def mark_user_verified(self, user_id: int) -> Optional[dict[str, Any]]:
        now = utc_now()
        async with self._write_lock:
            async with await self.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE;")
                try:
                    cur = await conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
                    user = await cur.fetchone()
                    if not user:
                        await conn.execute("ROLLBACK;")
                        return None

                    await conn.execute(
                        "UPDATE users SET is_verified = 1, last_active = ? WHERE user_id = ?",
                        (now, user_id),
                    )

                    reward_info: Optional[dict[str, Any]] = None
                    ref_cur = await conn.execute(
                        "SELECT * FROM referrals WHERE referred_id = ? AND status = 'pending'",
                        (user_id,),
                    )
                    ref = await ref_cur.fetchone()
                    if ref and user["is_banned"] == 0:
                        referrer_id = ref["referrer_id"]
                        ref_user_cur = await conn.execute(
                            "SELECT is_banned FROM users WHERE user_id = ?",
                            (referrer_id,),
                        )
                        ref_user = await ref_user_cur.fetchone()
                        if ref_user and ref_user["is_banned"] == 0:
                            reward_pts = int(ref["reward_points"])
                            if reward_pts > 0:
                                await conn.execute(
                                    "INSERT OR IGNORE INTO wallets (user_id, balance, updated_at) VALUES (?, 0, ?)",
                                    (referrer_id, now),
                                )
                                await conn.execute(
                                    "UPDATE wallets SET balance = balance + ?, updated_at = ? WHERE user_id = ?",
                                    (reward_pts, now, referrer_id),
                                )
                                w_cur = await conn.execute(
                                    "SELECT balance FROM wallets WHERE user_id = ?",
                                    (referrer_id,),
                                )
                                new_bal = (await w_cur.fetchone())["balance"]
                                await conn.execute(
                                    """
                                    INSERT INTO transactions (user_id, tx_type, amount, balance_after, reference_code, description, created_at)
                                    VALUES (?, 'referral_reward', ?, ?, ?, ?, ?)
                                    """,
                                    (
                                        referrer_id,
                                        reward_pts,
                                        new_bal,
                                        f"REF-{user_id}",
                                        f"مكافأة إحالة المستخدم #{user_id}",
                                        now,
                                    ),
                                )
                                await conn.execute(
                                    "UPDATE referrals SET status = 'rewarded', rewarded_at = ? WHERE id = ?",
                                    (now, ref["id"]),
                                )
                                await conn.execute(
                                    "UPDATE users SET referral_rewarded = 1 WHERE user_id = ?",
                                    (user_id,),
                                )
                                reward_info = {
                                    "referrer_id": referrer_id,
                                    "referred_id": user_id,
                                    "points": reward_pts,
                                }

                    await conn.execute("COMMIT;")
                    return reward_info
                except Exception:
                    await conn.execute("ROLLBACK;")
                    raise

    async def get_balance(self, user_id: int) -> int:
        now = utc_now()
        async with self._write_lock:
            async with await self.connect() as conn:
                await conn.execute(
                    "INSERT OR IGNORE INTO wallets (user_id, balance, updated_at) VALUES (?, 0, ?)",
                    (user_id, now),
                )
                await conn.commit()
                cur = await conn.execute("SELECT balance FROM wallets WHERE user_id = ?", (user_id,))
                row = await cur.fetchone()
                return int(row["balance"]) if row else 0

    async def adjust_points(
        self,
        user_id: int,
        delta: int,
        tx_type: str,
        description: str,
        reference_code: Optional[str] = None,
    ) -> tuple[bool, str, int]:
        if delta == 0:
            bal = await self.get_balance(user_id)
            return True, "تم", bal
        now = utc_now()
        async with self._write_lock:
            async with await self.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE;")
                try:
                    u_cur = await conn.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
                    if not await u_cur.fetchone():
                        await conn.execute("ROLLBACK;")
                        return False, "المستخدم غير موجود في قاعدة البيانات.", 0

                    await conn.execute(
                        "INSERT OR IGNORE INTO wallets (user_id, balance, updated_at) VALUES (?, 0, ?)",
                        (user_id, now),
                    )
                    w_cur = await conn.execute("SELECT balance FROM wallets WHERE user_id = ?", (user_id,))
                    current_bal = int((await w_cur.fetchone())["balance"])
                    new_bal = current_bal + delta
                    if new_bal < 0:
                        await conn.execute("ROLLBACK;")
                        return False, "الرصيد غير كافٍ ولا يُسمح بالرصيد السالب.", current_bal

                    await conn.execute(
                        "UPDATE wallets SET balance = ?, updated_at = ? WHERE user_id = ?",
                        (new_bal, now, user_id),
                    )
                    await conn.execute(
                        """
                        INSERT INTO transactions (user_id, tx_type, amount, balance_after, reference_code, description, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (user_id, tx_type, delta, new_bal, reference_code, description, now),
                    )
                    await conn.execute("COMMIT;")
                    return True, "تم تحديث الرصيد بنجاح.", new_bal
                except Exception:
                    await conn.execute("ROLLBACK;")
                    raise


db = Database(DB_PATH)


# ==============================================================================
# 3. خدمة المتجر والشراء الذري ونشر المنتجات والإشعارات
# ==============================================================================
class ShopService:
    def __init__(self, database: Database) -> None:
        self.db = database

    async def notify_owner(self, bot: Bot, text: str) -> None:
        try:
            await bot.send_message(chat_id=OWNER_ID, text=text)
        except Exception:
            pass

    async def publish_new_product(self, bot: Bot, product: dict[str, Any], variants: list[dict[str, Any]]) -> None:
        if product["status"] == "hidden":
            return
        lines = [
            "🆕 <b>منتج جديد في NOVA STORE!</b>",
            f"📦 <b>المنتج:</b> {product['name']}",
            f"📝 <b>الوصف:</b> {product['description']}",
            f"🚚 <b>طريقة التسليم:</b> {'تلقائي ⚡' if product['delivery_type'] == 'auto' else 'يدوي 🤝'}",
        ]
        if product.get("max_sales") is not None:
            lines.append(f"🎯 <b>الحد الأقصى للمبيعات:</b> {product['max_sales']}")
        if variants:
            lines.append("💎 <b>الباقات والأسعار:</b>")
            for v in variants:
                lines.append(f"• {v['title']}: <b>{v['price_points']}</b> نقطة (المتاح: {v['stock_qty']})")
        if STORE_CHANNEL_URL:
            lines.append(f"\n🔗 <a href='{STORE_CHANNEL_URL}'>قناة المتجر</a>")

        caption = "\n".join(lines)
        if STORE_CHANNEL_ID:
            try:
                if product.get("photo_file_id"):
                    await bot.send_photo(chat_id=STORE_CHANNEL_ID, photo=product["photo_file_id"], caption=caption)
                else:
                    await bot.send_message(chat_id=STORE_CHANNEL_ID, text=caption)
            except Exception:
                pass
        await self.notify_owner(bot, f"📢 تم نشر إعلان المنتج الجديد:\n{caption}")

    async def checkout_cart(
        self,
        bot: Bot,
        user_id: int,
        idempotency_key: Optional[str] = None,
    ) -> tuple[bool, str, list[dict[str, Any]]]:
        idem = idempotency_key or str(uuid.uuid4())
        now = utc_now()
        created_orders: list[dict[str, Any]] = []
        final_balance = 0

        async with self.db._write_lock:
            async with await self.db.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE;")
                try:
                    dup_cur = await conn.execute(
                        "SELECT order_code FROM orders WHERE idempotency_key = ?",
                        (idem,),
                    )
                    if await dup_cur.fetchone():
                        await conn.execute("ROLLBACK;")
                        return False, "تمت معالجة هذا الطلب مسبقاً لمنع التكرار.", []

                    c_cur = await conn.execute(
                        """
                        SELECT ci.id as cart_id, ci.product_id, ci.variant_id, ci.quantity,
                               p.name as product_name, p.status as prod_status,
                               p.delivery_type, p.manual_contact, p.max_sales, p.sales_count,
                               pv.title as variant_title, pv.price_points, pv.stock_qty, pv.is_active as var_active
                        FROM cart_items ci
                        JOIN products p ON p.id = ci.product_id
                        JOIN product_variants pv ON pv.id = ci.variant_id
                        WHERE ci.user_id = ?
                        ORDER BY ci.id ASC
                        """,
                        (user_id,),
                    )
                    rows = [dict(r) for r in await c_cur.fetchall()]
                    if not rows:
                        await conn.execute("ROLLBACK;")
                        return False, "سلة المشتريات فارغة.", []

                    is_vip = await self.db.is_user_vip(user_id)
                    discount_pct = float(await self.db._get_setting_tx(conn, "vip_discount_pct", "10.0")) if is_vip else 0.0

                    grand_total = 0
                    planned_items: list[dict[str, Any]] = []

                    for r in rows:
                        qty = int(r["quantity"])
                        if r["prod_status"] != "available" or r["var_active"] != 1:
                            await conn.execute("ROLLBACK;")
                            return False, f"المنتج أو الباقة ({r['product_name']} - {r['variant_title']}) غير متاح حالياً.", []

                        if r["max_sales"] is not None:
                            if int(r["sales_count"]) + qty > int(r["max_sales"]):
                                await conn.execute("ROLLBACK;")
                                return False, f"تم الوصول إلى الحد الأقصى المسموح لبيع المنتج ({r['product_name']}).", []

                        if int(r["stock_qty"]) < qty:
                            await conn.execute("ROLLBACK;")
                            return False, f"المخزون غير كافٍ للعنصر ({r['variant_title']}).", []

                        delivered_secrets: list[dict[str, Any]] = []
                        if r["delivery_type"] == "auto":
                            inv_cur = await conn.execute(
                                """
                                SELECT id, secret_data FROM inventory_items
                                WHERE variant_id = ? AND is_sold = 0
                                ORDER BY id ASC LIMIT ?
                                """,
                                (r["variant_id"], qty),
                            )
                            inv_rows = [dict(x) for x in await inv_cur.fetchall()]
                            if len(inv_rows) < qty:
                                await conn.execute("ROLLBACK;")
                                return False, f"العناصر الجاهزة للتسليم التلقائي غير كافية لـ ({r['variant_title']}).", []
                            delivered_secrets = inv_rows

                        raw_line = int(r["price_points"]) * qty
                        discounted_line = max(0, int(round(raw_line * (1.0 - discount_pct / 100.0)))) if is_vip else raw_line
                        grand_total += discounted_line
                        planned_items.append({**r, "qty": qty, "line_total": discounted_line, "secrets": delivered_secrets})

                    await conn.execute(
                        "INSERT OR IGNORE INTO wallets (user_id, balance, updated_at) VALUES (?, 0, ?)",
                        (user_id, now),
                    )
                    w_cur = await conn.execute("SELECT balance FROM wallets WHERE user_id = ?", (user_id,))
                    current_balance = int((await w_cur.fetchone())["balance"])
                    if current_balance < grand_total:
                        await conn.execute("ROLLBACK;")
                        return (
                            False,
                            f"رصيدك غير كافٍ. الإجمالي المطلوب: <b>{grand_total}</b> نقطة، ورصيدك الحالي: <b>{current_balance}</b> نقطة.",
                            [],
                        )

                    final_balance = current_balance - grand_total
                    await conn.execute(
                        "UPDATE wallets SET balance = ?, updated_at = ? WHERE user_id = ?",
                        (final_balance, now, user_id),
                    )

                    for idx, item in enumerate(planned_items):
                        order_code = generate_order_code()
                        item_idem = f"{idem}:{idx}"
                        qty = item["qty"]

                        v_upd = await conn.execute(
                            "UPDATE product_variants SET stock_qty = stock_qty - ? WHERE id = ? AND stock_qty >= ?",
                            (qty, item["variant_id"], qty),
                        )
                        if v_upd.rowcount != 1:
                            await conn.execute("ROLLBACK;")
                            return False, "تعذر تحديث المخزون بسبب عملية متزامنة. أعد المحاولة.", []

                        await conn.execute(
                            "UPDATE products SET sales_count = sales_count + ? WHERE id = ?",
                            (qty, item["product_id"]),
                        )

                        payload_text: Optional[str] = None
                        if item["delivery_type"] == "auto":
                            secret_values: list[str] = []
                            for inv in item["secrets"]:
                                upd = await conn.execute(
                                    """
                                    UPDATE inventory_items
                                    SET is_sold = 1, sold_to = ?, order_code = ?, sold_at = ?
                                    WHERE id = ? AND is_sold = 0
                                    """,
                                    (user_id, order_code, now, inv["id"]),
                                )
                                if upd.rowcount != 1:
                                    await conn.execute("ROLLBACK;")
                                    return False, "تعذر حجز عنصر المخزون بسبب عملية متزامنة. أعد المحاولة.", []
                                secret_values.append(inv["secret_data"])
                            payload_text = "\n".join(secret_values)
                            order_status = "completed"
                        else:
                            payload_text = item["manual_contact"] or "يرجى التواصل مع الإدارة لاستلام طلبك."
                            order_status = "pending"

                        await conn.execute(
                            """
                            INSERT INTO orders (
                                order_code, buyer_id, product_id, variant_id, item_label,
                                quantity, total_points, delivery_type, delivery_payload,
                                status, idempotency_key, created_at, updated_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                order_code,
                                user_id,
                                item["product_id"],
                                item["variant_id"],
                                f"{item['product_name']} — {item['variant_title']}",
                                qty,
                                item["line_total"],
                                item["delivery_type"],
                                payload_text,
                                order_status,
                                item_idem,
                                now,
                                now,
                            ),
                        )

                        await conn.execute(
                            """
                            INSERT INTO transactions (user_id, tx_type, amount, balance_after, reference_code, description, created_at)
                            VALUES (?, 'purchase', ?, ?, ?, ?, ?)
                            """,
                            (
                                user_id,
                                -item["line_total"],
                                final_balance,
                                order_code,
                                f"شراء {item['product_name']} ({item['variant_title']}) ×{qty}",
                                now,
                            ),
                        )

                        created_orders.append(
                            {
                                "order_code": order_code,
                                "buyer_id": user_id,
                                "item_label": f"{item['product_name']} — {item['variant_title']}",
                                "quantity": qty,
                                "total_points": item["line_total"],
                                "delivery_type": item["delivery_type"],
                                "delivery_payload": payload_text,
                                "status": order_status,
                            }
                        )

                    await conn.execute("DELETE FROM cart_items WHERE user_id = ?", (user_id,))
                    await conn.execute("COMMIT;")

                except Exception:
                    await conn.execute("ROLLBACK;")
                    raise

        for o in created_orders:
            if o["delivery_type"] == "auto":
                user_msg = (
                    f"✅ <b>تم إتمام طلبك بنجاح!</b>\n"
                    f"🧾 <b>رقم الطلب:</b> <code>{o['order_code']}</code>\n"
                    f"📦 <b>العنصر:</b> {o['item_label']} (×{o['quantity']})\n"
                    f"💰 <b>الخصم:</b> {o['total_points']} نقطة\n"
                    f"⚡ <b>بيانات التسليم التلقائي:</b>\n<code>{o['delivery_payload']}</code>"
                )
            else:
                user_msg = (
                    f"⏳ <b>تم تسجيل طلبك (تسليم يدوي)</b>\n"
                    f"🧾 <b>رقم الطلب:</b> <code>{o['order_code']}</code>\n"
                    f"📦 <b>العنصر:</b> {o['item_label']} (×{o['quantity']})\n"
                    f"💰 <b>المبلغ المخصوم:</b> {o['total_points']} نقطة\n"
                    f"🤝 <b>بيانات التواصل للتسليم:</b> {o['delivery_payload']}\n"
                    f"📌 <b>الحالة:</b> قيد الانتظار"
                )
            try:
                await bot.send_message(chat_id=user_id, text=user_msg)
            except Exception:
                pass

            owner_msg = (
                f"🛒 <b>عملية شراء جديدة في NOVA STORE</b>\n"
                f"🧾 <b>رقم الطلب:</b> <code>{o['order_code']}</code>\n"
                f"👤 <b>المشتري:</b> <code>{o['buyer_id']}</code>\n"
                f"📦 <b>العنصر:</b> {o['item_label']} (×{o['quantity']})\n"
                f"💰 <b>السعر:</b> {o['total_points']} نقطة\n"
                f"🚚 <b>النوع:</b> {'تلقائي' if o['delivery_type'] == 'auto' else 'يدوي'}\n"
                f"📌 <b>الحالة:</b> {o['status']}"
            )
            await self.notify_owner(bot, owner_msg)

        return True, f"تم إتمام الشراء بنجاح! رصيدك المتبقي: <b>{final_balance}</b> نقطة.", created_orders


shop_service = ShopService(db)


# ==============================================================================
# 4. طبقة الحماية والصيانة والاشتراك الإجباري والتحقق البشري
# ==============================================================================
class AccessGuardMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        user = None
        if isinstance(event, Message):
            user = event.from_user
        elif isinstance(event, CallbackQuery):
            user = event.from_user

        if not user:
            return await handler(event, data)

        if user.id == OWNER_ID:
            return await handler(event, data)

        if await db.get_setting("maintenance_mode", "0") == "1":
            text = "🛠️ <b>NOVA STORE في وضع الصيانة حالياً</b>\nنعمل على تحسين الخدمة، يرجى المحاولة لاحقاً."
            if isinstance(event, Message):
                await event.answer(text)
            elif isinstance(event, CallbackQuery):
                await event.answer("البوت في وضع الصيانة حالياً.", show_alert=True)
            return

        async with await db.connect() as conn:
            cur = await conn.execute(
                "SELECT is_banned, is_verified FROM users WHERE user_id = ?",
                (user.id,),
            )
            row = await cur.fetchone()

        if row and int(row["is_banned"]) == 1:
            msg = "🚫 تم حظر حسابك من استخدام البوت. تواصل مع الإدارة للاستفسار."
            if isinstance(event, Message):
                await event.answer(msg)
            elif isinstance(event, CallbackQuery):
                await event.answer(msg, show_alert=True)
            return

        is_start_cmd = isinstance(event, Message) and (event.text or "").startswith("/start")
        is_captcha_cb = isinstance(event, CallbackQuery) and (event.data or "").startswith("captcha:")

        if (not row or int(row["is_verified"]) == 0) and not (is_start_cmd or is_captcha_cb):
            prompt = "🛡️ يرجى إتمام التحقق البشري أولاً عبر إرسال /start."
            if isinstance(event, Message):
                await event.answer(prompt)
            elif isinstance(event, CallbackQuery):
                await event.answer(prompt, show_alert=True)
            return

        if row and int(row["is_verified"]) == 1 and not is_captcha_cb:
            missing_channels = await self._get_missing_channels(event, user.id)
            if missing_channels:
                kb_rows: List[List[InlineKeyboardButton]] = []
                for ch in missing_channels:
                    kb_rows.append([InlineKeyboardButton(text=f"📢 اشترك في: {ch['title']}", url=ch["invite_link"])])
                kb_rows.append([InlineKeyboardButton(text="✅ تحققت من الاشتراك", callback_data="check_sub")])
                kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
                warn = "🔒 <b>الاشتراك الإجباري مطلوب</b>\nيرجى الاشتراك في القنوات/المجموعات التالية ثم الضغط على زر التحقق:"
                if isinstance(event, Message):
                    await event.answer(warn, reply_markup=kb)
                elif isinstance(event, CallbackQuery):
                    await safe_edit_or_send(event, warn, reply_markup=kb, answer_cb=True)
                return

        return await handler(event, data)

    async def _get_missing_channels(self, event: TelegramObject, user_id: int) -> List[dict[str, Any]]:
        bot = event.bot
        if not bot:
            return []
        async with await db.connect() as conn:
            cur = await conn.execute("SELECT id, title, chat_id, invite_link FROM forced_channels ORDER BY id ASC")
            channels = [dict(r) for r in await cur.fetchall()]

        missing: List[dict[str, Any]] = []
        for ch in channels:
            raw_id = str(ch["chat_id"]).strip()
            chat_target: int | str = int(raw_id) if raw_id.lstrip("-").isdigit() else raw_id
            try:
                member = await bot.get_chat_member(chat_id=chat_target, user_id=user_id)
                if member.status in ("left", "kicked"):
                    missing.append(ch)
            except Exception:
                missing.append(ch)
        return missing


# ==============================================================================
# 5. لوحات الأزرار التفاعلية (للمستخدم ولوحة الإدارة)
# ==============================================================================
FRUITS = [
    ("🍎 تفاحة", "apple"),
    ("🍌 موز", "banana"),
    ("🍇 عنب", "grape"),
    ("🍓 فراولة", "strawberry"),
    ("🍊 برتقال", "orange"),
    ("🍉 بطيخ", "watermelon"),
]


def captcha_kb() -> tuple[str, InlineKeyboardMarkup]:
    target_label, target_key = random.choice(FRUITS)
    options = FRUITS.copy()
    random.shuffle(options)
    builder = InlineKeyboardBuilder()
    for label, key in options:
        builder.button(text=label, callback_data=f"captcha:{key}:{target_key}")
    builder.adjust(3)
    return target_label, builder.as_markup()


def main_menu_kb(categories: List[dict[str, Any]], is_owner: bool = False) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for cat in categories:
        builder.button(text=f"💠 {cat['name']}", callback_data=f"cat:{cat['id']}")
    builder.button(text="🛒 سلة المشتريات", callback_data="cart:view")
    builder.button(text="🛍️ سوق الأعضاء", callback_data="mkt:browse")
    builder.button(text="💰 المحفظة والنقاط", callback_data="wallet:home")
    builder.button(text="☀️ المكافأة اليومية", callback_data="daily:claim")
    builder.button(text="👑 عضوية VIP", callback_data="vip:home")
    builder.button(text="🎁 المهام والرعاة", callback_data="tasks:list")
    builder.button(text="🎟️ شحن كود", callback_data="promo:ask")
    builder.button(text="👥 الإحالات", callback_data="ref:home")
    builder.button(text="📦 طلباتي", callback_data="orders:mine")
    if is_owner:
        builder.button(text="⚙️ لوحة تحكم المالك", callback_data="admin:home")
    builder.adjust(2)
    return builder.as_markup()


def back_main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="menu:main")]]
    )


def products_kb(products: List[dict[str, Any]], category_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for p in products:
        badge = "🟢" if p["status"] == "available" else "🔴"
        builder.button(text=f"{badge} {p['name']}", callback_data=f"prod:{p['id']}")
    builder.button(text="⬅️ الأقسام", callback_data="menu:main")
    builder.adjust(1)
    return builder.as_markup()


def product_detail_kb(product: dict[str, Any], variants: List[dict[str, Any]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if product["status"] == "available":
        for v in variants:
            stock_txt = f"متبقي: {v['stock_qty']}" if v["stock_qty"] > 0 else "نفد"
            builder.button(
                text=f"➕ {v['title']} — {v['price_points']} نقطة ({stock_txt})",
                callback_data=f"addcart:{product['id']}:{v['id']}",
            )
    builder.button(text="⭐ تقييم / مراجعة المنتج", callback_data=f"rev:ask:{product['id']}")
    builder.button(text="💬 عرض التقييمات", callback_data=f"rev:list:{product['id']}")
    builder.button(text="🛒 عرض السلة", callback_data="cart:view")
    builder.button(text="⬅️ رجوع للقسم", callback_data=f"cat:{product['category_id']}")
    builder.adjust(1)
    return builder.as_markup()


def rating_choice_kb(product_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for stars in range(1, 6):
        builder.button(text=f"{'⭐' * stars} ({stars})", callback_data=f"rev:rate:{product_id}:{stars}")
    builder.button(text="⬅️ رجوع للمنتج", callback_data=f"prod:{product_id}")
    builder.adjust(2)
    return builder.as_markup()


def cart_kb(has_items: bool) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if has_items:
        builder.button(text="✅ تأكيد وإتمام الشراء", callback_data="cart:checkout")
        builder.button(text="🗑️ إفراغ السلة", callback_data="cart:clear")
    builder.button(text="🏠 القائمة الرئيسية", callback_data="menu:main")
    builder.adjust(1)
    return builder.as_markup()


def wallet_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="☀️ المكافأة اليومية", callback_data="daily:claim")
    builder.button(text="📜 سجل المعاملات", callback_data="wallet:tx")
    builder.button(text="🎟️ استخدام كود شحن", callback_data="promo:ask")
    builder.button(text="🏠 القائمة الرئيسية", callback_data="menu:main")
    builder.adjust(1)
    return builder.as_markup()


def vip_kb(price_pts: int, discount_pct: float, is_vip: bool) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if not is_vip:
        builder.button(
            text=f"👑 تفعيل VIP (30 يوم) — {price_pts} نقطة (خصم {discount_pct}%)",
            callback_data="vip:buy",
        )
    builder.button(text="🏠 القائمة الرئيسية", callback_data="menu:main")
    builder.adjust(1)
    return builder.as_markup()


def tasks_kb(tasks: List[dict[str, Any]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for t in tasks:
        builder.button(text=f"🔗 {t['title']} (+{t['reward_points']})", url=t["invite_link"])
        builder.button(text=f"✅ تحقق من مهمة #{t['id']}", callback_data=f"task:verify:{t['id']}")
    builder.button(text="🏠 القائمة الرئيسية", callback_data="menu:main")
    builder.adjust(2)
    return builder.as_markup()


def marketplace_kb(items: List[dict[str, Any]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for it in items:
        builder.button(
            text=f"🛍️ {it['title']} — {it['price_points']} نقطة (مخزون: {it['stock_qty']})",
            callback_data=f"mkt:buy:{it['id']}",
        )
    builder.button(text="➕ عرض منتج / خدمة للبيع", callback_data="mkt:create")
    builder.button(text="🏠 القائمة الرئيسية", callback_data="menu:main")
    builder.adjust(1)
    return builder.as_markup()


def admin_panel_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="📂 الأقسام والمنتجات", callback_data="adm:cats")
    builder.button(text="📦 إدارة الطلبات", callback_data="adm:orders")
    builder.button(text="🛍️ سوق الأعضاء", callback_data="adm:mkt")
    builder.button(text="💰 إضافة/خصم نقاط", callback_data="adm:points")
    builder.button(text="👑 منح VIP لمستخدم", callback_data="adm:vip_grant")
    builder.button(text="👤 حظر/فك حظر مستخدم", callback_data="adm:ban")
    builder.button(text="🎁 المهام والرعاة", callback_data="adm:tasks")
    builder.button(text="🔒 الاشتراك الإجباري", callback_data="adm:force_ch")
    builder.button(text="🎟️ أكواد الشحن", callback_data="adm:promos")
    builder.button(text="👥 إعدادات الإحالة واليومي", callback_data="adm:ref_cfg")
    builder.button(text="📢 رسالة جماعية", callback_data="adm:broadcast")
    builder.button(text="📊 إحصائيات وتقارير", callback_data="adm:stats")
    builder.button(text="🛠️ وضع الصيانة", callback_data="adm:maint")
    builder.button(text="🏠 القائمة الرئيسية", callback_data="menu:main")
    builder.adjust(2)
    return builder.as_markup()


def admin_categories_kb(categories: List[dict[str, Any]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ إضافة قسم جديد", callback_data="adm:cat_add")
    for c in categories:
        status_icon = "🟢" if c["is_active"] else "⚪"
        builder.button(text=f"{status_icon} {c['name']}", callback_data=f"adm:cat_open:{c['id']}")
    builder.button(text="⬅️ لوحة الإدارة", callback_data="admin:home")
    builder.adjust(1)
    return builder.as_markup()


def admin_products_kb(products: List[dict[str, Any]], category_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ إضافة منتج هنا", callback_data=f"adm:prod_add:{category_id}")
    builder.button(text="✏️ تعديل اسم القسم", callback_data=f"adm:cat_edit:{category_id}")
    builder.button(text="🗑️ حذف القسم", callback_data=f"adm:cat_del:{category_id}")
    for p in products:
        builder.button(text=f"📦 {p['name']} [{p['status']}]", callback_data=f"adm:prod_open:{p['id']}")
    builder.button(text="⬅️ الأقسام", callback_data="adm:cats")
    builder.adjust(1)
    return builder.as_markup()


def admin_product_manage_kb(product: dict[str, Any], variants: List[dict[str, Any]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ إضافة عنصر/باقة للمنتج", callback_data=f"adm:var_add:{product['id']}")
    for v in variants:
        builder.button(
            text=f"📥 شحن مخزون: {v['title']} ({v['stock_qty']})",
            callback_data=f"adm:inv_add:{product['id']}:{v['id']}",
        )
    builder.button(text="🔄 تغيير الحالة (متاح/غير متاح/مخفي)", callback_data=f"adm:prod_status:{product['id']}")
    builder.button(text="🎯 تحديد حد أقصى للمبيعات", callback_data=f"adm:prod_maxsales:{product['id']}")
    builder.button(text="🗑️ حذف المنتج", callback_data=f"adm:prod_del:{product['id']}")
    builder.button(text="⬅️ منتجات القسم", callback_data=f"adm:cat_open:{product['category_id']}")
    builder.adjust(1)
    return builder.as_markup()


def admin_orders_kb(orders: List[dict[str, Any]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for o in orders[:10]:
        if o["status"] == "pending":
            builder.button(text=f"✅ إتمام {o['order_code']}", callback_data=f"adm:ord_set:{o['id']}:completed")
            builder.button(text=f"❌ رفض {o['order_code']}", callback_data=f"adm:ord_set:{o['id']}:rejected")
    builder.button(text="⬅️ لوحة الإدارة", callback_data="admin:home")
    builder.adjust(2)
    return builder.as_markup()


def admin_marketplace_kb(items: List[dict[str, Any]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="⚙️ تعديل نسبة العمولة", callback_data="adm:mkt_fee")
    for it in items:
        builder.button(text=f"✅ موافقة #{it['id']} ({it['title']})", callback_data=f"adm:mkt_act:{it['id']}:approve")
        builder.button(text=f"❌ رفض #{it['id']}", callback_data=f"adm:mkt_act:{it['id']}:reject")
    builder.button(text="⬅️ لوحة الإدارة", callback_data="admin:home")
    builder.adjust(2)
    return builder.as_markup()


def admin_tasks_kb(tasks: List[dict[str, Any]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ إضافة مهمة راعٍ", callback_data="adm:task_add")
    for t in tasks:
        state_lbl = "تعطيل" if t["is_active"] else "تفعيل"
        builder.button(text=f"🔄 {state_lbl} #{t['id']}", callback_data=f"adm:task_toggle:{t['id']}")
        builder.button(text=f"✏️ مكافأة #{t['id']}", callback_data=f"adm:task_rew:{t['id']}")
    builder.button(text="⬅️ لوحة الإدارة", callback_data="admin:home")
    builder.adjust(2)
    return builder.as_markup()


def admin_promos_kb(promos: List[dict[str, Any]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ إنشاء كود شحن", callback_data="adm:promo_add")
    for p in promos:
        state_lbl = "تعطيل" if p["is_active"] else "تفعيل"
        builder.button(text=f"🔄 {state_lbl} {p['code']}", callback_data=f"adm:promo_toggle:{p['id']}")
    builder.button(text="⬅️ لوحة الإدارة", callback_data="admin:home")
    builder.adjust(2)
    return builder.as_markup()


# ==============================================================================
# 6. حالات FSM ومعالجات المستخدم والمالك
# ==============================================================================
class UserStates(StatesGroup):
    waiting_promo_code = State()
    waiting_review_comment = State()
    mkt_title = State()
    mkt_desc = State()
    mkt_price = State()
    mkt_stock = State()
    mkt_delivery = State()


class AdminStates(StatesGroup):
    add_category = State()
    edit_category = State()
    prod_name = State()
    prod_desc = State()
    prod_photo = State()
    prod_delivery = State()
    prod_contact = State()
    prod_maxsales = State()
    var_title = State()
    var_price = State()
    var_stock = State()
    inv_secrets = State()
    points_user = State()
    points_amount = State()
    vip_user = State()
    ban_user = State()
    task_title = State()
    task_chat = State()
    task_link = State()
    task_reward = State()
    task_edit_reward = State()
    force_title = State()
    force_chat = State()
    force_link = State()
    promo_code = State()
    promo_points = State()
    promo_uses = State()
    ref_reward = State()
    mkt_fee = State()
    broadcast_text = State()


user_router = Router(name="user_router")
admin_router = Router(name="admin_router")
admin_router.message.filter(F.from_user.id == OWNER_ID)
admin_router.callback_query.filter(F.from_user.id == OWNER_ID)


async def render_main_menu(target: Message | CallbackQuery, user_id: int) -> None:
    async with await db.connect() as conn:
        cur = await conn.execute("SELECT * FROM categories WHERE is_active = 1 ORDER BY sort_order ASC, id ASC")
        cats = [dict(r) for r in await cur.fetchall()]
    bal = await db.get_balance(user_id)
    vip_badge = "👑 VIP" if await db.is_user_vip(user_id) else "عضو عادي"
    text = (
        "🌟 <b>مرحباً بك في NOVA STORE</b>\n"
        "متجرك المتكامل للخدمات، المنتجات، ونقاط المكافآت.\n"
        f"🏅 <b>العضوية:</b> {vip_badge}\n"
        f"💰 <b>رصيدك الحالي:</b> <code>{bal}</code> نقطة\n\n"
        "اختر من القائمة أدناه:"
    )
    kb = main_menu_kb(cats, is_owner=(user_id == OWNER_ID))
    await safe_edit_or_send(target, text, reply_markup=kb, answer_cb=True)


@user_router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    args = (message.text or "").split(maxsplit=1)
    ref_id: Optional[int] = None
    if len(args) > 1 and args[1].startswith("ref_"):
        raw_ref = args[1].replace("ref_", "", 1)
        if raw_ref.isdigit():
            ref_id = int(raw_ref)

    user_row = await db.ensure_user(
        user_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
        referrer_id=ref_id,
    )

    if int(user_row["is_verified"]) == 0 and message.from_user.id != OWNER_ID:
        target_label, kb = captcha_kb()
        await message.answer(
            f"🛡️ <b>التحقق البشري — NOVA STORE</b>\n"
            f"للتأكد من أنك مستخدم حقيقي، اضغط على الفاكهة التالية: <b>{target_label}</b>",
            reply_markup=kb,
        )
        return

    await render_main_menu(message, message.from_user.id)


@user_router.callback_query(F.data.startswith("captcha:"))
async def cb_captcha(callback: CallbackQuery) -> None:
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await callback.answer("بيانات غير صالحة.", show_alert=True)
        return
    _, chosen, expected = parts
    if chosen != expected:
        target_label, kb = captcha_kb()
        await callback.answer("❌ اختيار خاطئ، حاول مجدداً.", show_alert=True)
        await safe_edit_or_send(
            callback,
            f"🛡️ <b>التحقق البشري — NOVA STORE</b>\nاختر الفاكهة الصحيحة: <b>{target_label}</b>",
            reply_markup=kb,
            answer_cb=False,
        )
        return

    reward_info = await db.mark_user_verified(callback.from_user.id)
    await callback.answer("✅ تم التحقق بنجاح!", show_alert=False)
    if reward_info and callback.bot:
        try:
            await callback.bot.send_message(
                chat_id=reward_info["referrer_id"],
                text=(
                    f"🎉 <b>مكافأة إحالة جديدة!</b>\n"
                    f"انضم مستخدم جديد عبر رابطك وأتم التحقق البشري.\n"
                    f"💰 تم إضافة <b>{reward_info['points']}</b> نقطة إلى محفظتك."
                ),
            )
        except Exception:
            pass
    await render_main_menu(callback, callback.from_user.id)


@user_router.callback_query(F.data == "check_sub")
async def cb_check_sub(callback: CallbackQuery) -> None:
    await callback.answer("تم التحقق من الاشتراك.", show_alert=False)
    await render_main_menu(callback, callback.from_user.id)


@user_router.callback_query(F.data == "menu:main")
async def cb_main_menu(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await render_main_menu(callback, callback.from_user.id)


@user_router.callback_query(F.data == "daily:claim")
async def cb_daily_claim(callback: CallbackQuery) -> None:
    ok, msg, _ = await db.claim_daily_reward(callback.from_user.id)
    await callback.answer("تمت العملية." if ok else "غير متاح الآن.", show_alert=not ok)
    await safe_edit_or_send(callback, msg, reply_markup=back_main_kb(), answer_cb=False)


@user_router.callback_query(F.data == "vip:home")
async def cb_vip_home(callback: CallbackQuery) -> None:
    price_pts = int(await db.get_setting("vip_price_points", "500"))
    discount_pct = float(await db.get_setting("vip_discount_pct", "10.0"))
    is_vip = await db.is_user_vip(callback.from_user.id)
    status_txt = "مفعّلة 👑" if is_vip else "غير مفعّلة"
    text = (
        "👑 <b>عضوية VIP — NOVA STORE</b>\n\n"
        f"📌 <b>الحالة الحالية:</b> {status_txt}\n"
        f"💸 <b>خصم المشتريات:</b> {discount_pct}% على باقات المتجر\n"
        f"☀️ <b>مكافأة يومية مضاعفة:</b> ضعف النقاط اليومية\n"
        f"💎 <b>سعر الاشتراك (30 يوماً):</b> <code>{price_pts}</code> نقطة"
    )
    await safe_edit_or_send(callback, text, reply_markup=vip_kb(price_pts, discount_pct, is_vip), answer_cb=True)


@user_router.callback_query(F.data == "vip:buy")
async def cb_vip_buy(callback: CallbackQuery) -> None:
    uid = callback.from_user.id
    price_pts = int(await db.get_setting("vip_price_points", "500"))
    ok, msg, new_bal = await db.adjust_points(
        user_id=uid,
        delta=-price_pts,
        tx_type="vip_upgrade",
        description="تفعيل عضوية VIP لمدة 30 يوماً",
        reference_code="VIP-30D",
    )
    if not ok:
        await callback.answer(msg, show_alert=True)
        return
    granted = await db.grant_vip(uid, days=30)
    if not granted:
        await callback.answer("تعذر تفعيل العضوية.", show_alert=True)
        return
    await callback.answer("👑 تم تفعيل عضوية VIP بنجاح!", show_alert=True)
    await safe_edit_or_send(
        callback,
        f"👑 <b>مبروك! تم تفعيل عضوية VIP لمدة 30 يوماً.</b>\n💰 رصيدك الحالي: <code>{new_bal}</code> نقطة",
        reply_markup=back_main_kb(),
        answer_cb=False,
    )


@user_router.callback_query(F.data.startswith("cat:"))
async def cb_open_category(callback: CallbackQuery) -> None:
    cat_id = int((callback.data or "").split(":")[1])
    async with await db.connect() as conn:
        c_cur = await conn.execute("SELECT * FROM categories WHERE id = ? AND is_active = 1", (cat_id,))
        cat = await c_cur.fetchone()
        if not cat:
            await callback.answer("القسم غير متاح.", show_alert=True)
            return
        p_cur = await conn.execute(
            "SELECT * FROM products WHERE category_id = ? AND status != 'hidden' ORDER BY id DESC",
            (cat_id,),
        )
        prods = [dict(r) for r in await p_cur.fetchall()]

    text = f"💠 <b>قسم: {cat['name']}</b>\nاختر منتجاً لعرض التفاصيل والباقات:"
    await safe_edit_or_send(callback, text, reply_markup=products_kb(prods, cat_id), answer_cb=True)


@user_router.callback_query(F.data.startswith("prod:"))
async def cb_product_detail(callback: CallbackQuery) -> None:
    prod_id = int((callback.data or "").split(":")[1])
    async with await db.connect() as conn:
        p_cur = await conn.execute("SELECT * FROM products WHERE id = ? AND status != 'hidden'", (prod_id,))
        prod = await p_cur.fetchone()
        if not prod:
            await callback.answer("المنتج غير متاح.", show_alert=True)
            return
        v_cur = await conn.execute(
            "SELECT * FROM product_variants WHERE product_id = ? AND is_active = 1 ORDER BY price_points ASC",
            (prod_id,),
        )
        variants = [dict(r) for r in await v_cur.fetchall()]
        r_cur = await conn.execute(
            "SELECT COALESCE(AVG(rating), 0) as avg_r, COUNT(*) as cnt FROM product_reviews WHERE product_id = ?",
            (prod_id,),
        )
        r_row = await r_cur.fetchone()

    p_dict = dict(prod)
    avg_rating = float(r_row["avg_r"]) if r_row else 0.0
    rev_count = int(r_row["cnt"]) if r_row else 0
    rating_line = f"⭐ <b>التقييم:</b> {avg_rating:.1f} / 5 ({rev_count} مراجعة)\n" if rev_count > 0 else "⭐ <b>التقييم:</b> لا توجد تقييمات بعد\n"

    status_label = "🟢 متاح" if p_dict["status"] == "available" else "🔴 غير متاح"
    delivery_label = "⚡ تسليم تلقائي" if p_dict["delivery_type"] == "auto" else "🤝 تسليم يدوي"
    max_sales_line = (
        f"📊 <b>المبيعات:</b> {p_dict['sales_count']} / {p_dict['max_sales']}\n"
        if p_dict["max_sales"] is not None
        else ""
    )
    caption = (
        f"📦 <b>{p_dict['name']}</b>\n"
        f"📝 <b>الوصف:</b> {p_dict['description']}\n"
        f"{rating_line}"
        f"📌 <b>الحالة:</b> {status_label}\n"
        f"🚚 <b>طريقة التسليم:</b> {delivery_label}\n"
        f"{max_sales_line}\n"
        f"اختر باقة/عنصر لإضافته إلى السلة:"
    )
    kb = product_detail_kb(p_dict, variants)

    if p_dict.get("photo_file_id") and callback.message:
        await safe_delete_message(callback.message)
        await callback.message.answer_photo(photo=p_dict["photo_file_id"], caption=caption, reply_markup=kb)
        try:
            await callback.answer()
        except Exception:
            pass
    else:
        await safe_edit_or_send(callback, caption, reply_markup=kb, answer_cb=True)


@user_router.callback_query(F.data.startswith("rev:ask:"))
async def cb_review_ask(callback: CallbackQuery) -> None:
    prod_id = int((callback.data or "").split(":")[2])
    await safe_edit_or_send(
        callback,
        "⭐ <b>تقييم المنتج</b>\nاختر عدد النجوم المناسب لتجربتك:",
        reply_markup=rating_choice_kb(prod_id),
        answer_cb=True,
    )


@user_router.callback_query(F.data.startswith("rev:rate:"))
async def cb_review_rate(callback: CallbackQuery, state: FSMContext) -> None:
    parts = (callback.data or "").split(":")
    prod_id, stars = int(parts[2]), int(parts[3])
    await state.update_data(review_prod_id=prod_id, review_stars=stars)
    await state.set_state(UserStates.waiting_review_comment)
    await safe_edit_or_send(
        callback,
        f"✍️ اخترت <b>{stars} ⭐</b>. أرسل الآن نص مراجعتك أو رأيك في المنتج:",
        reply_markup=back_main_kb(),
        answer_cb=True,
    )


@user_router.message(UserStates.waiting_review_comment)
async def msg_review_comment(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    comment = (message.text or "").strip()
    if not comment:
        await message.answer("❌ يرجى كتابة نص المراجعة.", reply_markup=back_main_kb())
        return
    prod_id = int(data["review_prod_id"])
    stars = int(data["review_stars"])
    uid = message.from_user.id
    now = utc_now()
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO product_reviews (product_id, user_id, rating, comment, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(product_id, user_id) DO UPDATE SET
                    rating = excluded.rating,
                    comment = excluded.comment,
                    created_at = excluded.created_at
                """,
                (prod_id, uid, stars, comment, now),
            )
            await conn.commit()
    await message.answer("✅ شكراً لك! تم حفظ تقييمك ومراجعتك بنجاح.", reply_markup=back_main_kb())


@user_router.callback_query(F.data.startswith("rev:list:"))
async def cb_review_list(callback: CallbackQuery) -> None:
    prod_id = int((callback.data or "").split(":")[2])
    async with await db.connect() as conn:
        cur = await conn.execute(
            "SELECT rating, comment, created_at FROM product_reviews WHERE product_id = ? ORDER BY id DESC LIMIT 8",
            (prod_id,),
        )
        rows = [dict(r) for r in await cur.fetchall()]

    if not rows:
        text = "💬 لا توجد مراجعات لهذا المنتج حتى الآن."
    else:
        lines = ["💬 <b>أحدث التقييمات والمراجعات:</b>\n"]
        for r in rows:
            lines.append(f"• {'⭐' * int(r['rating'])} ({r['rating']}/5) — {r['comment']} <i>[{r['created_at']}]</i>")
        text = "\n".join(lines)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ رجوع للمنتج", callback_data=f"prod:{prod_id}")]]
    )
    await safe_edit_or_send(callback, text, reply_markup=kb, answer_cb=True)


@user_router.callback_query(F.data.startswith("addcart:"))
async def cb_add_to_cart(callback: CallbackQuery) -> None:
    _, prod_s, var_s = (callback.data or "").split(":")
    prod_id, var_id = int(prod_s), int(var_s)
    user_id = callback.from_user.id
    now = utc_now()

    async with db._write_lock:
        async with await db.connect() as conn:
            p_cur = await conn.execute("SELECT status FROM products WHERE id = ?", (prod_id,))
            p_row = await p_cur.fetchone()
            if not p_row or p_row["status"] != "available":
                await callback.answer("المنتج غير متاح للشراء حالياً.", show_alert=True)
                return

            v_cur = await conn.execute(
                "SELECT stock_qty, is_active FROM product_variants WHERE id = ? AND product_id = ?",
                (var_id, prod_id),
            )
            v_row = await v_cur.fetchone()
            if not v_row or int(v_row["is_active"]) != 1 or int(v_row["stock_qty"]) <= 0:
                await callback.answer("العنصر نفد من المخزون.", show_alert=True)
                return

            existing_cur = await conn.execute(
                "SELECT id, quantity FROM cart_items WHERE user_id = ? AND variant_id = ?",
                (user_id, var_id),
            )
            ex = await existing_cur.fetchone()
            new_qty = (int(ex["quantity"]) + 1) if ex else 1
            if new_qty > int(v_row["stock_qty"]):
                await callback.answer("الكمية المطلوبة تتجاوز المخزون المتوفر.", show_alert=True)
                return

            if ex:
                await conn.execute("UPDATE cart_items SET quantity = ?, added_at = ? WHERE id = ?", (new_qty, now, ex["id"]))
            else:
                await conn.execute(
                    "INSERT INTO cart_items (user_id, product_id, variant_id, quantity, added_at) VALUES (?, ?, ?, 1, ?)",
                    (user_id, prod_id, var_id, now),
                )
            await conn.commit()

    await callback.answer("🛒 تمت الإضافة إلى السلة بنجاح!", show_alert=False)


@user_router.callback_query(F.data == "cart:view")
async def cb_view_cart(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    async with await db.connect() as conn:
        cur = await conn.execute(
            """
            SELECT ci.quantity, p.name as prod_name, pv.title as var_title, pv.price_points
            FROM cart_items ci
            JOIN products p ON p.id = ci.product_id
            JOIN product_variants pv ON pv.id = ci.variant_id
            WHERE ci.user_id = ?
            ORDER BY ci.id ASC
            """,
            (user_id,),
        )
        items = [dict(r) for r in await cur.fetchall()]

    bal = await db.get_balance(user_id)
    if not items:
        text = f"🛒 <b>سلة المشتريات فارغة</b>\n💰 <b>رصيدك:</b> <code>{bal}</code> نقطة"
        await safe_edit_or_send(callback, text, reply_markup=cart_kb(False), answer_cb=True)
        return

    is_vip = await db.is_user_vip(user_id)
    discount_pct = float(await db.get_setting("vip_discount_pct", "10.0")) if is_vip else 0.0

    lines = ["🛒 <b>سلة المشتريات — NOVA STORE</b>\n"]
    raw_total = 0
    for idx, it in enumerate(items, start=1):
        sub = int(it["price_points"]) * int(it["quantity"])
        raw_total += sub
        lines.append(f"{idx}. <b>{it['prod_name']}</b> — {it['var_title']} ×{it['quantity']} = <b>{sub}</b> نقطة")

    final_total = max(0, int(round(raw_total * (1.0 - discount_pct / 100.0)))) if is_vip else raw_total
    lines.append(f"\n💎 <b>الإجمالي الكلي:</b> <code>{final_total}</code> نقطة")
    if is_vip and final_total != raw_total:
        lines.append(f"👑 <i>يتضمن خصم VIP ({discount_pct}%) من أصل {raw_total} نقطة</i>")
    lines.append(f"💰 <b>رصيدك الحالي:</b> <code>{bal}</code> نقطة")
    await safe_edit_or_send(callback, "\n".join(lines), reply_markup=cart_kb(True), answer_cb=True)


@user_router.callback_query(F.data == "cart:clear")
async def cb_clear_cart(callback: CallbackQuery) -> None:
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute("DELETE FROM cart_items WHERE user_id = ?", (callback.from_user.id,))
            await conn.commit()
    await callback.answer("🗑️ تم إفراغ السلة.")
    await cb_view_cart(callback)


@user_router.callback_query(F.data == "cart:checkout")
async def cb_checkout(callback: CallbackQuery) -> None:
    if not callback.bot:
        return
    idem_key = f"chk:{callback.from_user.id}:{uuid.uuid4().hex}"
    ok, msg, _ = await shop_service.checkout_cart(callback.bot, callback.from_user.id, idempotency_key=idem_key)
    await callback.answer("تمت معالجة الطلب." if ok else "تعذر إتمام الشراء.", show_alert=not ok)
    await safe_edit_or_send(callback, msg, reply_markup=back_main_kb(), answer_cb=False)


@user_router.callback_query(F.data == "wallet:home")
async def cb_wallet_home(callback: CallbackQuery) -> None:
    bal = await db.get_balance(callback.from_user.id)
    text = f"💰 <b>محفظتي — NOVA STORE</b>\nرصيدك الحالي: <code>{bal}</code> نقطة"
    await safe_edit_or_send(callback, text, reply_markup=wallet_kb(), answer_cb=True)


@user_router.callback_query(F.data == "wallet:tx")
async def cb_wallet_tx(callback: CallbackQuery) -> None:
    async with await db.connect() as conn:
        cur = await conn.execute(
            "SELECT * FROM transactions WHERE user_id = ? ORDER BY id DESC LIMIT 12",
            (callback.from_user.id,),
        )
        txs = [dict(r) for r in await cur.fetchall()]

    if not txs:
        text = "📜 لا توجد معاملات مسجلة في محفظتك بعد."
    else:
        lines = ["📜 <b>آخر المعاملات المالية:</b>\n"]
        for t in txs:
            sign = "+" if int(t["amount"]) > 0 else ""
            lines.append(f"• {sign}<b>{t['amount']}</b> نقطة | {t['description']} | <i>{t['created_at']}</i>")
        text = "\n".join(lines)

    await safe_edit_or_send(callback, text, reply_markup=wallet_kb(), answer_cb=True)


@user_router.callback_query(F.data == "promo:ask")
async def cb_promo_ask(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(UserStates.waiting_promo_code)
    await safe_edit_or_send(callback, "🎟️ أرسل كود الشحن الآن:", reply_markup=back_main_kb(), answer_cb=True)


@user_router.message(UserStates.waiting_promo_code)
async def msg_redeem_promo(message: Message, state: FSMContext) -> None:
    code = (message.text or "").strip().upper()
    await state.clear()
    if not code:
        await message.answer("❌ كود غير صالح.", reply_markup=back_main_kb())
        return

    now = utc_now()
    user_id = message.from_user.id
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                p_cur = await conn.execute("SELECT * FROM promo_codes WHERE code = ?", (code,))
                promo = await p_cur.fetchone()
                if not promo or int(promo["is_active"]) != 1:
                    await conn.execute("ROLLBACK;")
                    await message.answer("❌ الكود غير موجود أو معطّل.", reply_markup=back_main_kb())
                    return

                if int(promo["used_count"]) >= int(promo["max_uses"]):
                    await conn.execute("ROLLBACK;")
                    await message.answer("❌ تم استنفاد الحد الأقصى لاستخدام هذا الكود.", reply_markup=back_main_kb())
                    return

                u_cur = await conn.execute(
                    "SELECT id FROM promo_redemptions WHERE promo_id = ? AND user_id = ?",
                    (promo["id"], user_id),
                )
                if await u_cur.fetchone():
                    await conn.execute("ROLLBACK;")
                    await message.answer("⚠️ لقد استخدمت هذا الكود مسبقاً.", reply_markup=back_main_kb())
                    return

                pts = int(promo["points"])
                upd = await conn.execute(
                    "UPDATE promo_codes SET used_count = used_count + 1 WHERE id = ? AND used_count < max_uses",
                    (promo["id"],),
                )
                if upd.rowcount != 1:
                    await conn.execute("ROLLBACK;")
                    await message.answer("❌ تم استنفاد الكود للتو.", reply_markup=back_main_kb())
                    return

                await conn.execute(
                    "INSERT INTO promo_redemptions (promo_id, user_id, points_awarded, redeemed_at) VALUES (?, ?, ?, ?)",
                    (promo["id"], user_id, pts, now),
                )
                await conn.execute(
                    "INSERT OR IGNORE INTO wallets (user_id, balance, updated_at) VALUES (?, 0, ?)",
                    (user_id, now),
                )
                await conn.execute(
                    "UPDATE wallets SET balance = balance + ?, updated_at = ? WHERE user_id = ?",
                    (pts, now, user_id),
                )
                b_cur = await conn.execute("SELECT balance FROM wallets WHERE user_id = ?", (user_id,))
                new_bal = int((await b_cur.fetchone())["balance"])
                await conn.execute(
                    """
                    INSERT INTO transactions (user_id, tx_type, amount, balance_after, reference_code, description, created_at)
                    VALUES (?, 'promo_code', ?, ?, ?, ?, ?)
                    """,
                    (user_id, pts, new_bal, code, f"شحن عبر الكود {code}", now),
                )
                await conn.execute("COMMIT;")
            except Exception:
                await conn.execute("ROLLBACK;")
                raise

    await message.answer(
        f"🎉 تم شحن <b>{pts}</b> نقطة بنجاح!\n💰 رصيدك الجديد: <code>{new_bal}</code> نقطة.",
        reply_markup=back_main_kb(),
    )


@user_router.callback_query(F.data == "ref:home")
async def cb_referral_home(callback: CallbackQuery) -> None:
    bot_info = await callback.bot.get_me() if callback.bot else None
    bot_user = bot_info.username if bot_info and bot_info.username else ""
    link = f"https://t.me/{bot_user}?start=ref_{callback.from_user.id}" if bot_user else f"/start ref_{callback.from_user.id}"
    reward_cfg = await db.get_setting("referral_reward", "50")

    async with await db.connect() as conn:
        cur = await conn.execute(
            "SELECT COUNT(*) as cnt, COALESCE(SUM(CASE WHEN status='rewarded' THEN reward_points ELSE 0 END), 0) as pts FROM referrals WHERE referrer_id = ?",
            (callback.from_user.id,),
        )
        row = await cur.fetchone()

    text = (
        f"👥 <b>نظام الإحالات — NOVA STORE</b>\n"
        f"🎁 مكافأة كل إحالة ناجحة (بعد التحقق البشري): <b>{reward_cfg}</b> نقطة\n"
        f"📊 عدد إحالاتك: <b>{row['cnt']}</b> | الأرباح المحققة: <b>{row['pts']}</b> نقطة\n\n"
        f"🔗 رابط الإحالة الخاص بك:\n<code>{link}</code>"
    )
    await safe_edit_or_send(callback, text, reply_markup=back_main_kb(), answer_cb=True)


@user_router.callback_query(F.data == "tasks:list")
async def cb_tasks_list(callback: CallbackQuery) -> None:
    async with await db.connect() as conn:
        cur = await conn.execute("SELECT * FROM tasks WHERE is_active = 1 ORDER BY id ASC")
        tasks = [dict(r) for r in await cur.fetchall()]

    text = "🎁 <b>المهام والرعاة</b>\nاشترك في القناة أو المجموعة ثم اضغط على زر التحقق للحصول على النقاط:"
    await safe_edit_or_send(callback, text, reply_markup=tasks_kb(tasks), answer_cb=True)


@user_router.callback_query(F.data.startswith("task:verify:"))
async def cb_task_verify(callback: CallbackQuery) -> None:
    task_id = int((callback.data or "").split(":")[2])
    user_id = callback.from_user.id
    now = utc_now()

    async with await db.connect() as conn:
        t_cur = await conn.execute("SELECT * FROM tasks WHERE id = ? AND is_active = 1", (task_id,))
        task = await t_cur.fetchone()
        if not task:
            await callback.answer("المهمة غير متاحة.", show_alert=True)
            return

        done_cur = await conn.execute(
            "SELECT id FROM task_completions WHERE task_id = ? AND user_id = ?",
            (task_id, user_id),
        )
        if await done_cur.fetchone():
            await callback.answer("⚠️ لقد استلمت مكافأة هذه المهمة مسبقاً.", show_alert=True)
            return

    raw_chat = str(task["chat_id"]).strip()
    chat_target: int | str = int(raw_chat) if raw_chat.lstrip("-").isdigit() else raw_chat
    try:
        member = await callback.bot.get_chat_member(chat_id=chat_target, user_id=user_id)
        if member.status in ("left", "kicked"):
            await callback.answer("❌ لم يتم رصد اشتراكك بعد. اشترك أولاً ثم أعد المحاولة.", show_alert=True)
            return
    except Exception:
        await callback.answer("❌ تعذر التحقق من الاشتراك. تأكد من انضمامك ثم حاول مجدداً.", show_alert=True)
        return

    pts = int(task["reward_points"])
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                chk = await conn.execute(
                    "SELECT id FROM task_completions WHERE task_id = ? AND user_id = ?",
                    (task_id, user_id),
                )
                if await chk.fetchone():
                    await conn.execute("ROLLBACK;")
                    await callback.answer("⚠️ تم احتساب هذه المهمة مسبقاً.", show_alert=True)
                    return

                await conn.execute(
                    "INSERT INTO task_completions (task_id, user_id, reward_points, completed_at) VALUES (?, ?, ?, ?)",
                    (task_id, user_id, pts, now),
                )
                await conn.execute(
                    "INSERT OR IGNORE INTO wallets (user_id, balance, updated_at) VALUES (?, 0, ?)",
                    (user_id, now),
                )
                await conn.execute(
                    "UPDATE wallets SET balance = balance + ?, updated_at = ? WHERE user_id = ?",
                    (pts, now, user_id),
                )
                b_cur = await conn.execute("SELECT balance FROM wallets WHERE user_id = ?", (user_id,))
                new_bal = int((await b_cur.fetchone())["balance"])
                await conn.execute(
                    """
                    INSERT INTO transactions (user_id, tx_type, amount, balance_after, reference_code, description, created_at)
                    VALUES (?, 'task_reward', ?, ?, ?, ?, ?)
                    """,
                    (user_id, pts, new_bal, f"TASK-{task_id}", f"مكافأة مهمة: {task['title']}", now),
                )
                await conn.execute("COMMIT;")
            except Exception:
                await conn.execute("ROLLBACK;")
                raise

    await callback.answer(f"🎉 مبروك! حصلت على {pts} نقطة.", show_alert=True)
    await cb_tasks_list(callback)


@user_router.callback_query(F.data == "orders:mine")
async def cb_orders_mine(callback: CallbackQuery) -> None:
    async with await db.connect() as conn:
        cur = await conn.execute(
            "SELECT * FROM orders WHERE buyer_id = ? ORDER BY id DESC LIMIT 10",
            (callback.from_user.id,),
        )
        orders = [dict(r) for r in await cur.fetchall()]

    if not orders:
        text = "📦 لا توجد لديك طلبات حتى الآن."
    else:
        lines = ["📦 <b>طلباتي — NOVA STORE</b>\n"]
        for o in orders:
            lines.append(
                f"• <code>{o['order_code']}</code> | {o['item_label']} ×{o['quantity']} | "
                f"<b>{o['total_points']}</b> نقطة | الحالة: <b>{o['status']}</b>"
            )
            if o["status"] == "completed" and o["delivery_payload"]:
                lines.append(f"  ↳ التسليم: <code>{o['delivery_payload']}</code>")
        text = "\n".join(lines)

    await safe_edit_or_send(callback, text, reply_markup=back_main_kb(), answer_cb=True)


@user_router.callback_query(F.data == "mkt:browse")
async def cb_mkt_browse(callback: CallbackQuery) -> None:
    async with await db.connect() as conn:
        cur = await conn.execute(
            "SELECT * FROM marketplace_items WHERE status = 'approved' AND stock_qty > 0 ORDER BY id DESC"
        )
        items = [dict(r) for r in await cur.fetchall()]

    fee_pct = await db.get_setting("marketplace_fee_pct", "5.0")
    lines = [f"🛍️ <b>سوق الأعضاء — NOVA STORE</b>\nعمولة السوق المعتمدة: <b>{fee_pct}%</b>\n"]
    if not items:
        lines.append("لا توجد منتجات أو خدمات معروضة حالياً.")
    else:
        for it in items:
            lines.append(f"• #{it['id']} <b>{it['title']}</b> — {it['description']} (<b>{it['price_points']}</b> نقطة)")

    await safe_edit_or_send(callback, "\n".join(lines), reply_markup=marketplace_kb(items), answer_cb=True)


@user_router.callback_query(F.data == "mkt:create")
async def cb_mkt_create(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(UserStates.mkt_title)
    await safe_edit_or_send(
        callback,
        "📝 أرسل عنوان المنتج أو الخدمة التي ترغب بعرضها في السوق:",
        reply_markup=back_main_kb(),
        answer_cb=True,
    )


@user_router.message(UserStates.mkt_title)
async def mkt_step_title(message: Message, state: FSMContext) -> None:
    title = (message.text or "").strip()
    if not title:
        await message.answer("❌ يرجى إدخال عنوان غير فارغ.")
        return
    await state.update_data(title=title)
    await state.set_state(UserStates.mkt_desc)
    await message.answer("📄 أرسل وصفاً واضحاً للمنتج أو الخدمة:")


@user_router.message(UserStates.mkt_desc)
async def mkt_step_desc(message: Message, state: FSMContext) -> None:
    desc = (message.text or "").strip()
    if not desc:
        await message.answer("❌ يرجى إدخال وصف غير فارغ.")
        return
    await state.update_data(desc=desc)
    await state.set_state(UserStates.mkt_price)
    await message.answer("💰 أرسل السعر بالنقاط (رقم صحيح أكبر من 0):")


@user_router.message(UserStates.mkt_price)
async def mkt_step_price(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("❌ يرجى إدخال رقم صحيح أكبر من الصفر.")
        return
    await state.update_data(price=int(raw))
    await state.set_state(UserStates.mkt_stock)
    await message.answer("📦 أرسل الكمية المتوفرة (رقم صحيح أكبر من 0):")


@user_router.message(UserStates.mkt_stock)
async def mkt_step_stock(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("❌ يرجى إدخال كمية صحيحة أكبر من الصفر.")
        return
    await state.update_data(stock=int(raw))
    await state.set_state(UserStates.mkt_delivery)
    await message.answer("🚚 أرسل بيانات التسليم أو وسيلة التواصل لتسليم المشتري:")


@user_router.message(UserStates.mkt_delivery)
async def mkt_step_delivery(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    delivery_info = (message.text or "").strip()
    if not delivery_info:
        await message.answer("❌ بيانات التسليم مطلوبة.", reply_markup=back_main_kb())
        return
    now = utc_now()
    seller_id = message.from_user.id

    async with db._write_lock:
        async with await db.connect() as conn:
            cur = await conn.execute(
                """
                INSERT INTO marketplace_items (seller_id, title, description, price_points, stock_qty, delivery_info, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (seller_id, data["title"], data["desc"], data["price"], data["stock"], delivery_info, now),
            )
            await conn.commit()
            item_id = cur.lastrowid

    await message.answer(
        f"✅ تم إرسال طلب عرض المنتج #{item_id} للمراجعة من قِبل الإدارة. لن يظهر للعامة قبل الموافقة.",
        reply_markup=back_main_kb(),
    )
    if message.bot:
        await shop_service.notify_owner(
            message.bot,
            f"🛍️ <b>طلب جديد في سوق الأعضاء #{item_id}</b>\n"
            f"👤 البائع: <code>{seller_id}</code>\n"
            f"📦 العنوان: {data['title']}\n"
            f"💰 السعر: {data['price']} نقطة | الكمية: {data['stock']}",
        )


@user_router.callback_query(F.data.startswith("mkt:buy:"))
async def cb_mkt_buy(callback: CallbackQuery) -> None:
    item_id = int((callback.data or "").split(":")[2])
    buyer_id = callback.from_user.id
    now = utc_now()
    order_code = generate_order_code()

    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                it_cur = await conn.execute(
                    "SELECT * FROM marketplace_items WHERE id = ? AND status = 'approved' AND stock_qty > 0",
                    (item_id,),
                )
                item = await it_cur.fetchone()
                if not item:
                    await conn.execute("ROLLBACK;")
                    await callback.answer("❌ المنتج غير متاح أو نفد.", show_alert=True)
                    return

                seller_id = int(item["seller_id"])
                if seller_id == buyer_id:
                    await conn.execute("ROLLBACK;")
                    await callback.answer("❌ لا يمكنك شراء منتجك الخاص.", show_alert=True)
                    return

                item_title = str(item["title"])
                item_delivery = str(item["delivery_info"])
                price = int(item["price_points"])
                fee_pct = float(await db._get_setting_tx(conn, "marketplace_fee_pct", "5.0"))
                fee_pts = int(round(price * (fee_pct / 100.0)))
                seller_net = max(0, price - fee_pts)

                await conn.execute("INSERT OR IGNORE INTO wallets (user_id, balance, updated_at) VALUES (?, 0, ?)", (buyer_id, now))
                await conn.execute("INSERT OR IGNORE INTO wallets (user_id, balance, updated_at) VALUES (?, 0, ?)", (seller_id, now))

                b_cur = await conn.execute("SELECT balance FROM wallets WHERE user_id = ?", (buyer_id,))
                buyer_bal = int((await b_cur.fetchone())["balance"])
                if buyer_bal < price:
                    await conn.execute("ROLLBACK;")
                    await callback.answer("❌ رصيدك غير كافٍ لإتمام الشراء.", show_alert=True)
                    return

                new_buyer_bal = buyer_bal - price
                await conn.execute("UPDATE wallets SET balance = ?, updated_at = ? WHERE user_id = ?", (new_buyer_bal, now, buyer_id))

                s_cur = await conn.execute("SELECT balance FROM wallets WHERE user_id = ?", (seller_id,))
                seller_bal = int((await s_cur.fetchone())["balance"]) + seller_net
                await conn.execute("UPDATE wallets SET balance = ?, updated_at = ? WHERE user_id = ?", (seller_bal, now, seller_id))

                new_stock = int(item["stock_qty"]) - 1
                new_status = "sold" if new_stock <= 0 else "approved"
                m_upd = await conn.execute(
                    "UPDATE marketplace_items SET stock_qty = ?, status = ? WHERE id = ? AND stock_qty > 0",
                    (new_stock, new_status, item_id),
                )
                if m_upd.rowcount != 1:
                    await conn.execute("ROLLBACK;")
                    await callback.answer("❌ تعذر إتمام العملية، حاول مجدداً.", show_alert=True)
                    return

                await conn.execute(
                    """
                    INSERT INTO orders (
                        order_code, buyer_id, seller_id, marketplace_item_id, item_label,
                        quantity, total_points, delivery_type, delivery_payload, status, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, 1, ?, 'manual', ?, 'pending', ?, ?)
                    """,
                    (
                        order_code,
                        buyer_id,
                        seller_id,
                        item_id,
                        f"[سوق الأعضاء] {item_title}",
                        price,
                        item_delivery,
                        now,
                        now,
                    ),
                )

                await conn.execute(
                    """
                    INSERT INTO transactions (user_id, tx_type, amount, balance_after, reference_code, description, created_at)
                    VALUES (?, 'mkt_buy', ?, ?, ?, ?, ?)
                    """,
                    (buyer_id, -price, new_buyer_bal, order_code, f"شراء من السوق: {item_title}", now),
                )
                await conn.execute(
                    """
                    INSERT INTO transactions (user_id, tx_type, amount, balance_after, reference_code, description, created_at)
                    VALUES (?, 'mkt_sale', ?, ?, ?, ?, ?)
                    """,
                    (seller_id, seller_net, seller_bal, order_code, f"بيع في السوق (بعد العمولة): {item_title}", now),
                )
                await conn.execute("COMMIT;")
            except Exception:
                await conn.execute("ROLLBACK;")
                raise

    await callback.answer("✅ تم الشراء بنجاح!", show_alert=False)
    if callback.message:
        await callback.message.answer(
            f"✅ <b>تم شراء عنصر من سوق الأعضاء</b>\n"
            f"🧾 رقم الطلب: <code>{order_code}</code>\n"
            f"📦 المنتج: <b>{item_title}</b>\n"
            f"🚚 بيانات التسليم: <code>{item_delivery}</code>",
            reply_markup=back_main_kb(),
        )
    if callback.bot:
        try:
            await callback.bot.send_message(
                chat_id=seller_id,
                text=(
                    f"🎉 <b>تم بيع منتجك في سوق الأعضاء!</b>\n"
                    f"🧾 رقم الطلب: <code>{order_code}</code>\n"
                    f"📦 المنتج: <b>{item_title}</b>\n"
                    f"💰 صافي أرباحك: <b>{seller_net}</b> نقطة (العمولة: {fee_pts})"
                ),
            )
        except Exception:
            pass
        await shop_service.notify_owner(
            callback.bot,
            f"🛍️ <b>عملية بيع في سوق الأعضاء</b> | طلب <code>{order_code}</code> | البائع <code>{seller_id}</code> -> المشتري <code>{buyer_id}</code> | السعر {price} | العمولة {fee_pts}",
        )


# ==============================================================================
# لوحة تحكم المالك
# ==============================================================================
@admin_router.message(Command("admin"))
@admin_router.callback_query(F.data == "admin:home")
async def admin_home(event: Message | CallbackQuery, state: Optional[FSMContext] = None) -> None:
    if state is not None:
        await state.clear()
    text = "⚙️ <b>لوحة تحكم المالك — NOVA STORE</b>\nاختر القسم المطلوب إدارته:"
    await safe_edit_or_send(event, text, reply_markup=admin_panel_kb(), answer_cb=True)


@admin_router.callback_query(F.data == "adm:cats")
async def adm_cats(callback: CallbackQuery) -> None:
    async with await db.connect() as conn:
        cur = await conn.execute("SELECT * FROM categories ORDER BY sort_order ASC, id ASC")
        cats = [dict(r) for r in await cur.fetchall()]
    await safe_edit_or_send(callback, "📂 <b>إدارة الأقسام</b>", reply_markup=admin_categories_kb(cats), answer_cb=True)


@admin_router.callback_query(F.data == "adm:cat_add")
async def adm_cat_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.add_category)
    if callback.message:
        await callback.message.answer("➕ أرسل اسم القسم الجديد:")
    await callback.answer()


@admin_router.message(AdminStates.add_category)
async def adm_cat_add_save(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    await state.clear()
    if not name:
        await message.answer("❌ اسم القسم فارغ.")
        return
    try:
        async with db._write_lock:
            async with await db.connect() as conn:
                await conn.execute(
                    "INSERT INTO categories (name, sort_order, is_active, created_at) VALUES (?, 0, 1, ?)",
                    (name, utc_now()),
                )
                await conn.commit()
        await message.answer(f"✅ تم إضافة القسم: <b>{name}</b>", reply_markup=admin_panel_kb())
    except Exception as e:
        await message.answer(f"❌ تعذر إضافة القسم: {e}", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data.startswith("adm:cat_open:"))
async def adm_cat_open(callback: CallbackQuery) -> None:
    cat_id = int((callback.data or "").split(":")[2])
    async with await db.connect() as conn:
        c_cur = await conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,))
        cat = await c_cur.fetchone()
        if not cat:
            await callback.answer("القسم غير موجود.", show_alert=True)
            return
        p_cur = await conn.execute("SELECT * FROM products WHERE category_id = ? ORDER BY id DESC", (cat_id,))
        prods = [dict(r) for r in await p_cur.fetchall()]
    await safe_edit_or_send(callback, f"📂 <b>القسم: {cat['name']}</b>", reply_markup=admin_products_kb(prods, cat_id), answer_cb=True)


@admin_router.callback_query(F.data.startswith("adm:cat_edit:"))
async def adm_cat_edit(callback: CallbackQuery, state: FSMContext) -> None:
    cat_id = int((callback.data or "").split(":")[2])
    await state.update_data(edit_cat_id=cat_id)
    await state.set_state(AdminStates.edit_category)
    if callback.message:
        await callback.message.answer("✏️ أرسل الاسم الجديد للقسم:")
    await callback.answer()


@admin_router.message(AdminStates.edit_category)
async def adm_cat_edit_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    new_name = (message.text or "").strip()
    if not new_name:
        await message.answer("❌ الاسم فارغ.", reply_markup=admin_panel_kb())
        return
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute("UPDATE categories SET name = ? WHERE id = ?", (new_name, data["edit_cat_id"]))
            await conn.commit()
    await message.answer("✅ تم تعديل اسم القسم.", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data.startswith("adm:cat_del:"))
async def adm_cat_del(callback: CallbackQuery) -> None:
    cat_id = int((callback.data or "").split(":")[2])
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
            await conn.commit()
    await callback.answer("🗑️ تم حذف القسم.", show_alert=True)
    await adm_cats(callback)


@admin_router.callback_query(F.data.startswith("adm:prod_add:"))
async def adm_prod_add(callback: CallbackQuery, state: FSMContext) -> None:
    cat_id = int((callback.data or "").split(":")[2])
    await state.update_data(cat_id=cat_id)
    await state.set_state(AdminStates.prod_name)
    if callback.message:
        await callback.message.answer("📦 أرسل اسم المنتج الجديد:")
    await callback.answer()


@admin_router.message(AdminStates.prod_name)
async def adm_prod_name(message: Message, state: FSMContext) -> None:
    await state.update_data(name=(message.text or "").strip())
    await state.set_state(AdminStates.prod_desc)
    await message.answer("📝 أرسل وصف المنتج:")


@admin_router.message(AdminStates.prod_desc)
async def adm_prod_desc(message: Message, state: FSMContext) -> None:
    await state.update_data(desc=(message.text or "").strip())
    await state.set_state(AdminStates.prod_photo)
    await message.answer("🖼️ أرسل صورة للمنتج الآن، أو أرسل كلمة <code>تخطي</code>:")


@admin_router.message(AdminStates.prod_photo)
async def adm_prod_photo(message: Message, state: FSMContext) -> None:
    photo_id: Optional[str] = None
    if message.photo:
        photo_id = message.photo[-1].file_id
    elif (message.text or "").strip().lower() not in ("تخطي", "skip", "-"):
        await message.answer("❌ أرسل صورة صالحة أو اكتب <code>تخطي</code>.")
        return

    await state.update_data(photo_id=photo_id)
    await state.set_state(AdminStates.prod_delivery)
    await message.answer("🚚 حدد طريقة التسليم: اكتب <code>auto</code> للتسليم التلقائي أو <code>manual</code> للتسليم اليدوي:")


@admin_router.message(AdminStates.prod_delivery)
async def adm_prod_delivery(message: Message, state: FSMContext) -> None:
    dtype = (message.text or "").strip().lower()
    if dtype not in ("auto", "manual"):
        await message.answer("❌ اكتب <code>auto</code> أو <code>manual</code> فقط.")
        return
    await state.update_data(delivery_type=dtype)
    if dtype == "manual":
        await state.set_state(AdminStates.prod_contact)
        await message.answer("🤝 أرسل معلومات التواصل الخاصة بهذا المنتج (مثل @username أو رابط):")
    else:
        await _save_new_product(message, state, manual_contact=None)


@admin_router.message(AdminStates.prod_contact)
async def adm_prod_contact(message: Message, state: FSMContext) -> None:
    await _save_new_product(message, state, manual_contact=(message.text or "").strip())


async def _save_new_product(message: Message, state: FSMContext, manual_contact: Optional[str]) -> None:
    data = await state.get_data()
    await state.clear()
    now = utc_now()
    async with db._write_lock:
        async with await db.connect() as conn:
            cur = await conn.execute(
                """
                INSERT INTO products (category_id, name, description, photo_file_id, delivery_type, manual_contact, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'available', ?)
                """,
                (data["cat_id"], data["name"], data["desc"], data.get("photo_id"), data["delivery_type"], manual_contact, now),
            )
            await conn.commit()
            prod_id = cur.lastrowid

            p_cur = await conn.execute("SELECT * FROM products WHERE id = ?", (prod_id,))
            prod_dict = dict(await p_cur.fetchone())
            v_cur = await conn.execute("SELECT * FROM product_variants WHERE product_id = ?", (prod_id,))
            variants = [dict(r) for r in await v_cur.fetchall()]

    await message.answer(
        f"✅ تم إنشاء المنتج <b>{data['name']}</b> (#{prod_id}). أضف الآن باقاته/عناصره من إدارة المنتج.",
        reply_markup=admin_product_manage_kb(prod_dict, variants),
    )
    if message.bot:
        await shop_service.publish_new_product(message.bot, prod_dict, variants)


@admin_router.callback_query(F.data.startswith("adm:prod_open:"))
async def adm_prod_open(callback: CallbackQuery) -> None:
    prod_id = int((callback.data or "").split(":")[2])
    async with await db.connect() as conn:
        p_cur = await conn.execute("SELECT * FROM products WHERE id = ?", (prod_id,))
        prod = await p_cur.fetchone()
        if not prod:
            await callback.answer("المنتج غير موجود.", show_alert=True)
            return
        v_cur = await conn.execute("SELECT * FROM product_variants WHERE product_id = ? ORDER BY id ASC", (prod_id,))
        variants = [dict(r) for r in await v_cur.fetchall()]

    p_dict = dict(prod)
    text = (
        f"📦 <b>إدارة المنتج: {p_dict['name']}</b>\n"
        f"الحالة: <b>{p_dict['status']}</b> | التسليم: <b>{p_dict['delivery_type']}</b>\n"
        f"المبيعات: <b>{p_dict['sales_count']}</b> | الحد الأقصى: <b>{p_dict['max_sales'] or 'غير محدد'}</b>"
    )
    await safe_edit_or_send(callback, text, reply_markup=admin_product_manage_kb(p_dict, variants), answer_cb=True)


@admin_router.callback_query(F.data.startswith("adm:prod_status:"))
async def adm_prod_status(callback: CallbackQuery) -> None:
    prod_id = int((callback.data or "").split(":")[2])
    order_cycle = ["available", "unavailable", "hidden"]
    async with db._write_lock:
        async with await db.connect() as conn:
            cur = await conn.execute("SELECT status FROM products WHERE id = ?", (prod_id,))
            row = await cur.fetchone()
            if not row:
                return
            nxt = order_cycle[(order_cycle.index(row["status"]) + 1) % len(order_cycle)]
            await conn.execute("UPDATE products SET status = ? WHERE id = ?", (nxt, prod_id))
            await conn.commit()
    await callback.answer(f"تم تغيير الحالة إلى: {nxt}", show_alert=True)
    await adm_prod_open(callback)


@admin_router.callback_query(F.data.startswith("adm:prod_maxsales:"))
async def adm_prod_maxsales(callback: CallbackQuery, state: FSMContext) -> None:
    prod_id = int((callback.data or "").split(":")[2])
    await state.update_data(maxsales_prod_id=prod_id)
    await state.set_state(AdminStates.prod_maxsales)
    if callback.message:
        await callback.message.answer("🎯 أرسل الحد الأقصى لإجمالي المبيعات (أو اكتب <code>0</code> لإلغاء الحد):")
    await callback.answer()


@admin_router.message(AdminStates.prod_maxsales)
async def adm_prod_maxsales_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("❌ أرسل رقماً صحيحاً.")
        return
    val = int(raw)
    max_sales = None if val == 0 else val
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute("UPDATE products SET max_sales = ? WHERE id = ?", (max_sales, data["maxsales_prod_id"]))
            await conn.commit()
    await message.answer("✅ تم تحديث حد المبيعات.", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data.startswith("adm:prod_del:"))
async def adm_prod_del(callback: CallbackQuery) -> None:
    prod_id = int((callback.data or "").split(":")[2])
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute("DELETE FROM products WHERE id = ?", (prod_id,))
            await conn.commit()
    await callback.answer("🗑️ تم حذف المنتج.", show_alert=True)
    await admin_home(callback, None)


@admin_router.callback_query(F.data.startswith("adm:var_add:"))
async def adm_var_add(callback: CallbackQuery, state: FSMContext) -> None:
    prod_id = int((callback.data or "").split(":")[2])
    await state.update_data(var_prod_id=prod_id)
    await state.set_state(AdminStates.var_title)
    if callback.message:
        await callback.message.answer("💎 أرسل اسم العنصر/الباقة (مثال: باقة 100 وحدة):")
    await callback.answer()


@admin_router.message(AdminStates.var_title)
async def adm_var_title(message: Message, state: FSMContext) -> None:
    await state.update_data(var_title=(message.text or "").strip())
    await state.set_state(AdminStates.var_price)
    await message.answer("💰 أرسل سعر هذا العنصر بالنقاط:")


@admin_router.message(AdminStates.var_price)
async def adm_var_price(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("❌ أدخل رقماً صحيحاً.")
        return
    await state.update_data(var_price=int(raw))
    await state.set_state(AdminStates.var_stock)
    await message.answer("📦 أرسل الكمية الأولية في المخزون (رقم صحيح):")


@admin_router.message(AdminStates.var_stock)
async def adm_var_stock(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("❌ أدخل رقماً صحيحاً.")
        return
    data = await state.get_data()
    await state.clear()
    stock_qty = int(raw)
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute(
                "INSERT INTO product_variants (product_id, title, price_points, stock_qty, is_active) VALUES (?, ?, ?, ?, 1)",
                (data["var_prod_id"], data["var_title"], data["var_price"], stock_qty),
            )
            await conn.commit()
    await message.answer("✅ تم إضافة العنصر/الباقة بنجاح.", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data.startswith("adm:inv_add:"))
async def adm_inv_add(callback: CallbackQuery, state: FSMContext) -> None:
    _, _, prod_s, var_s = (callback.data or "").split(":")
    await state.update_data(inv_prod_id=int(prod_s), inv_var_id=int(var_s))
    await state.set_state(AdminStates.inv_secrets)
    if callback.message:
        await callback.message.answer(
            "📥 أرسل بيانات العناصر السرية للتسليم التلقائي (كل عنصر في سطر مستقل). سيتم تحديث المخزون تلقائياً:"
        )
    await callback.answer()


@admin_router.message(AdminStates.inv_secrets)
async def adm_inv_secrets_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    lines = [ln.strip() for ln in (message.text or "").splitlines() if ln.strip()]
    if not lines:
        await message.answer("❌ لم يتم إدخال أي عناصر.")
        return
    now = utc_now()
    var_id = data["inv_var_id"]
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                for secret in lines:
                    await conn.execute(
                        "INSERT INTO inventory_items (variant_id, secret_data, is_sold, created_at) VALUES (?, ?, 0, ?)",
                        (var_id, secret, now),
                    )
                await conn.execute(
                    "UPDATE product_variants SET stock_qty = stock_qty + ? WHERE id = ?",
                    (len(lines), var_id),
                )
                await conn.execute("COMMIT;")
            except Exception:
                await conn.execute("ROLLBACK;")
                raise
    await message.answer(f"✅ تمت إضافة <b>{len(lines)}</b> عنصر إلى المخزون وتحديث الكمية.", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data == "adm:orders")
async def adm_orders(callback: CallbackQuery) -> None:
    async with await db.connect() as conn:
        cur = await conn.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 10")
        orders = [dict(r) for r in await cur.fetchall()]
    if not orders:
        text = "📦 لا توجد طلبات حتى الآن."
    else:
        lines = ["📦 <b>إدارة الطلبات والمبيعات</b>\n"]
        for o in orders:
            lines.append(
                f"• #{o['id']} <code>{o['order_code']}</code> | المشتري <code>{o['buyer_id']}</code> | "
                f"{o['item_label']} | <b>{o['total_points']}</b> | <b>{o['status']}</b>"
            )
        text = "\n".join(lines)
    await safe_edit_or_send(callback, text, reply_markup=admin_orders_kb(orders), answer_cb=True)


@admin_router.callback_query(F.data.startswith("adm:ord_set:"))
async def adm_ord_set(callback: CallbackQuery) -> None:
    _, _, ord_s, new_status = (callback.data or "").split(":")
    ord_id = int(ord_s)
    now = utc_now()
    async with db._write_lock:
        async with await db.connect() as conn:
            cur = await conn.execute("SELECT * FROM orders WHERE id = ?", (ord_id,))
            order = await cur.fetchone()
            if not order:
                await callback.answer("الطلب غير موجود.", show_alert=True)
                return
            await conn.execute(
                "UPDATE orders SET status = ?, updated_at = ? WHERE id = ?",
                (new_status, now, ord_id),
            )
            await conn.commit()

    if callback.bot:
        try:
            await callback.bot.send_message(
                chat_id=order["buyer_id"],
                text=f"🔔 تم تحديث حالة طلبك <code>{order['order_code']}</code> إلى: <b>{new_status}</b>",
            )
        except Exception:
            pass
    await callback.answer("تم تحديث حالة الطلب.", show_alert=True)
    await adm_orders(callback)


@admin_router.callback_query(F.data == "adm:points")
async def adm_points(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.points_user)
    if callback.message:
        await callback.message.answer("💰 أرسل آيدي المستخدم (User ID) لتعديل رصيده:")
    await callback.answer()


@admin_router.message(AdminStates.points_user)
async def adm_points_user(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("❌ أدخل آيدي رقمي صحيح.")
        return
    await state.update_data(target_user=int(raw))
    await state.set_state(AdminStates.points_amount)
    await message.answer("➕/➖ أرسل مقدار النقاط (مثال: <code>100</code> للإضافة أو <code>-50</code> للخصم):")


@admin_router.message(AdminStates.points_amount)
async def adm_points_amount(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    raw = (message.text or "").strip()
    try:
        delta = int(raw)
    except ValueError:
        await message.answer("❌ أدخل رقماً صحيحاً.")
        return
    ok, msg, new_bal = await db.adjust_points(
        user_id=data["target_user"],
        delta=delta,
        tx_type="admin_adjust",
        description=f"تعديل إداري ({delta:+d})",
        reference_code="ADMIN",
    )
    await message.answer(f"{'✅' if ok else '❌'} {msg}\nالرصيد الحالي: <code>{new_bal}</code>", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data == "adm:vip_grant")
async def adm_vip_grant(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.vip_user)
    if callback.message:
        await callback.message.answer("👑 أرسل آيدي المستخدم لمنحه عضوية VIP لمدة 30 يوماً:")
    await callback.answer()


@admin_router.message(AdminStates.vip_user)
async def adm_vip_grant_save(message: Message, state: FSMContext) -> None:
    await state.clear()
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("❌ آيدي غير صالح.", reply_markup=admin_panel_kb())
        return
    uid = int(raw)
    ok = await db.grant_vip(uid, days=30)
    await message.answer(
        f"{'👑 تم منح عضوية VIP لمدة 30 يوماً للمستخدم' if ok else '❌ المستخدم غير موجود'} <code>{uid}</code>.",
        reply_markup=admin_panel_kb(),
    )


@admin_router.callback_query(F.data == "adm:ban")
async def adm_ban(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.ban_user)
    if callback.message:
        await callback.message.answer("👤 أرسل آيدي المستخدم لعكس حالة الحظر (حظر / فك حظر):")
    await callback.answer()


@admin_router.message(AdminStates.ban_user)
async def adm_ban_save(message: Message, state: FSMContext) -> None:
    await state.clear()
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("❌ آيدي غير صالح.", reply_markup=admin_panel_kb())
        return
    uid = int(raw)
    async with db._write_lock:
        async with await db.connect() as conn:
            cur = await conn.execute("SELECT is_banned FROM users WHERE user_id = ?", (uid,))
            row = await cur.fetchone()
            if not row:
                await message.answer("❌ المستخدم غير موجود.", reply_markup=admin_panel_kb())
                return
            nxt = 0 if int(row["is_banned"]) == 1 else 1
            await conn.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (nxt, uid))
            await conn.commit()
    await message.answer(
        f"✅ تم {'حظر' if nxt == 1 else 'فك حظر'} المستخدم <code>{uid}</code>.",
        reply_markup=admin_panel_kb(),
    )


@admin_router.callback_query(F.data == "adm:tasks")
async def adm_tasks(callback: CallbackQuery) -> None:
    async with await db.connect() as conn:
        cur = await conn.execute("SELECT * FROM tasks ORDER BY id ASC")
        tasks = [dict(r) for r in await cur.fetchall()]
    await safe_edit_or_send(callback, "🎁 <b>إدارة المهام والرعاة</b>", reply_markup=admin_tasks_kb(tasks), answer_cb=True)


@admin_router.callback_query(F.data == "adm:task_add")
async def adm_task_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.task_title)
    if callback.message:
        await callback.message.answer("📌 أرسل عنوان المهمة:")
    await callback.answer()


@admin_router.message(AdminStates.task_title)
async def adm_task_title(message: Message, state: FSMContext) -> None:
    await state.update_data(t_title=(message.text or "").strip())
    await state.set_state(AdminStates.task_chat)
    await message.answer("🆔 أرسل معرف القناة/المجموعة (مثل <code>-1001234567890</code> أو <code>@channel</code>):")


@admin_router.message(AdminStates.task_chat)
async def adm_task_chat(message: Message, state: FSMContext) -> None:
    await state.update_data(t_chat=(message.text or "").strip())
    await state.set_state(AdminStates.task_link)
    await message.answer("🔗 أرسل رابط الدعوة المباشر (https://t.me/...):")


@admin_router.message(AdminStates.task_link)
async def adm_task_link(message: Message, state: FSMContext) -> None:
    await state.update_data(t_link=(message.text or "").strip())
    await state.set_state(AdminStates.task_reward)
    await message.answer("💰 أرسل مكافأة المهمة بالنقاط:")


@admin_router.message(AdminStates.task_reward)
async def adm_task_reward(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("❌ أدخل رقماً صحيحاً.")
        return
    data = await state.get_data()
    await state.clear()
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute(
                "INSERT INTO tasks (title, chat_id, invite_link, reward_points, is_active, created_at) VALUES (?, ?, ?, ?, 1, ?)",
                (data["t_title"], data["t_chat"], data["t_link"], int(raw), utc_now()),
            )
            await conn.commit()
    await message.answer("✅ تم إضافة المهمة بنجاح.", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data.startswith("adm:task_toggle:"))
async def adm_task_toggle(callback: CallbackQuery) -> None:
    tid = int((callback.data or "").split(":")[2])
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute("UPDATE tasks SET is_active = CASE WHEN is_active = 1 THEN 0 ELSE 1 END WHERE id = ?", (tid,))
            await conn.commit()
    await callback.answer("تم تحديث حالة المهمة.")
    await adm_tasks(callback)


@admin_router.callback_query(F.data.startswith("adm:task_rew:"))
async def adm_task_rew(callback: CallbackQuery, state: FSMContext) -> None:
    tid = int((callback.data or "").split(":")[2])
    await state.update_data(edit_task_id=tid)
    await state.set_state(AdminStates.task_edit_reward)
    if callback.message:
        await callback.message.answer("💰 أرسل المكافأة الجديدة للمهمة:")
    await callback.answer()


@admin_router.message(AdminStates.task_edit_reward)
async def adm_task_rew_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("❌ رقم غير صالح.", reply_markup=admin_panel_kb())
        return
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute("UPDATE tasks SET reward_points = ? WHERE id = ?", (int(raw), data["edit_task_id"]))
            await conn.commit()
    await message.answer("✅ تم تحديث مكافأة المهمة.", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data == "adm:force_ch")
async def adm_force_ch(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.force_title)
    if callback.message:
        await callback.message.answer("🔒 لإضافة قناة/مجموعة اشتراك إجباري، أرسل اسمها:")
    await callback.answer()


@admin_router.message(AdminStates.force_title)
async def adm_force_title(message: Message, state: FSMContext) -> None:
    await state.update_data(f_title=(message.text or "").strip())
    await state.set_state(AdminStates.force_chat)
    await message.answer("🆔 أرسل معرف القناة/المجموعة (مثل <code>-1001234567890</code>):")


@admin_router.message(AdminStates.force_chat)
async def adm_force_chat(message: Message, state: FSMContext) -> None:
    await state.update_data(f_chat=(message.text or "").strip())
    await state.set_state(AdminStates.force_link)
    await message.answer("🔗 أرسل رابط الدعوة (https://t.me/...):")


@admin_router.message(AdminStates.force_link)
async def adm_force_link(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute(
                "INSERT OR REPLACE INTO forced_channels (title, chat_id, invite_link, created_at) VALUES (?, ?, ?, ?)",
                (data["f_title"], data["f_chat"], (message.text or "").strip(), utc_now()),
            )
            await conn.commit()
    await message.answer("✅ تم حفظ قناة الاشتراك الإجباري.", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data == "adm:promos")
async def adm_promos(callback: CallbackQuery) -> None:
    async with await db.connect() as conn:
        cur = await conn.execute("SELECT * FROM promo_codes ORDER BY id DESC LIMIT 10")
        promos = [dict(r) for r in await cur.fetchall()]
    await safe_edit_or_send(callback, "🎟️ <b>أكواد شحن النقاط</b>", reply_markup=admin_promos_kb(promos), answer_cb=True)


@admin_router.callback_query(F.data == "adm:promo_add")
async def adm_promo_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.promo_code)
    if callback.message:
        await callback.message.answer("🎟️ أرسل كوداً مخصصاً أو اكتب <code>عشوائي</code> لتوليد كود تلقائي:")
    await callback.answer()


@admin_router.message(AdminStates.promo_code)
async def adm_promo_code(message: Message, state: FSMContext) -> None:
    txt = (message.text or "").strip().upper()
    if txt in ("عشوائي", "RANDOM", "AUTO"):
        txt = "NOVA-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
    await state.update_data(p_code=txt)
    await state.set_state(AdminStates.promo_points)
    await message.answer(f"الكود: <code>{txt}</code>\n💰 أرسل عدد النقاط لكل استخدام:")


@admin_router.message(AdminStates.promo_points)
async def adm_promo_points(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("❌ أدخل رقماً صحيحاً أكبر من 0.")
        return
    await state.update_data(p_points=int(raw))
    await state.set_state(AdminStates.promo_uses)
    await message.answer("👥 أرسل الحد الأقصى لعدد المستخدمين المسموح لهم باستخدام الكود:")


@admin_router.message(AdminStates.promo_uses)
async def adm_promo_uses(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("❌ أدخل رقماً صحيحاً أكبر من 0.")
        return
    data = await state.get_data()
    await state.clear()
    try:
        async with db._write_lock:
            async with await db.connect() as conn:
                await conn.execute(
                    "INSERT INTO promo_codes (code, points, max_uses, used_count, is_active, created_at) VALUES (?, ?, ?, 0, 1, ?)",
                    (data["p_code"], data["p_points"], int(raw), utc_now()),
                )
                await conn.commit()
        await message.answer(
            f"✅ تم إنشاء الكود <code>{data['p_code']}</code> بقيمة <b>{data['p_points']}</b> نقطة لـ <b>{int(raw)}</b> مستخدم.",
            reply_markup=admin_panel_kb(),
        )
    except Exception as e:
        await message.answer(f"❌ تعذر إنشاء الكود: {e}", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data.startswith("adm:promo_toggle:"))
async def adm_promo_toggle(callback: CallbackQuery) -> None:
    pid = int((callback.data or "").split(":")[2])
    async with db._write_lock:
        async with await db.connect() as conn:
            await conn.execute("UPDATE promo_codes SET is_active = CASE WHEN is_active = 1 THEN 0 ELSE 1 END WHERE id = ?", (pid,))
            await conn.commit()
    await callback.answer("تم تحديث حالة الكود.")
    await adm_promos(callback)


@admin_router.callback_query(F.data == "adm:ref_cfg")
async def adm_ref_cfg(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.ref_reward)
    if callback.message:
        await callback.message.answer("👥 أرسل قيمة مكافأة الإحالة الجديدة بالنقاط:")
    await callback.answer()


@admin_router.message(AdminStates.ref_reward)
async def adm_ref_reward_save(message: Message, state: FSMContext) -> None:
    await state.clear()
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("❌ رقم غير صالح.", reply_markup=admin_panel_kb())
        return
    await db.set_setting("referral_reward", raw)
    await message.answer(f"✅ تم تحديث مكافأة الإحالة إلى <b>{raw}</b> نقطة.", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data == "adm:mkt")
async def adm_mkt(callback: CallbackQuery) -> None:
    async with await db.connect() as conn:
        cur = await conn.execute("SELECT * FROM marketplace_items WHERE status = 'pending' ORDER BY id ASC")
        items = [dict(r) for r in await cur.fetchall()]
    fee = await db.get_setting("marketplace_fee_pct", "5.0")
    lines = [f"🛍️ <b>طلبات سوق الأعضاء المعلقة</b> | العمولة الحالية: <b>{fee}%</b>\n"]
    for it in items:
        lines.append(f"• #{it['id']} <b>{it['title']}</b> | البائع <code>{it['seller_id']}</code> | {it['price_points']} نقطة")
    await safe_edit_or_send(callback, "\n".join(lines), reply_markup=admin_marketplace_kb(items), answer_cb=True)


@admin_router.callback_query(F.data == "adm:mkt_fee")
async def adm_mkt_fee(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.mkt_fee)
    if callback.message:
        await callback.message.answer("⚙️ أرسل نسبة عمولة السوق الجديدة (مثال: <code>5</code> أو <code>7.5</code>):")
    await callback.answer()


@admin_router.message(AdminStates.mkt_fee)
async def adm_mkt_fee_save(message: Message, state: FSMContext) -> None:
    await state.clear()
    try:
        val = float((message.text or "").strip())
        if val < 0 or val > 100:
            raise ValueError()
    except ValueError:
        await message.answer("❌ نسبة غير صالحة.", reply_markup=admin_panel_kb())
        return
    await db.set_setting("marketplace_fee_pct", str(val))
    await message.answer(f"✅ تم تحديث عمولة السوق إلى <b>{val}%</b>.", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data.startswith("adm:mkt_act:"))
async def adm_mkt_act(callback: CallbackQuery) -> None:
    _, _, item_s, action = (callback.data or "").split(":")
    item_id = int(item_s)
    new_status = "approved" if action == "approve" else "rejected"
    now = utc_now()
    async with db._write_lock:
        async with await db.connect() as conn:
            cur = await conn.execute("SELECT seller_id, title FROM marketplace_items WHERE id = ?", (item_id,))
            row = await cur.fetchone()
            if not row:
                return
            await conn.execute(
                "UPDATE marketplace_items SET status = ?, reviewed_at = ? WHERE id = ?",
                (new_status, now, item_id),
            )
            await conn.commit()
    if callback.bot:
        try:
            await callback.bot.send_message(
                chat_id=row["seller_id"],
                text=f"🛍️ تم تحديث حالة عرضك (<b>{row['title']}</b>) في سوق الأعضاء إلى: <b>{new_status}</b>",
            )
        except Exception:
            pass
    await callback.answer("تم التحديث.", show_alert=True)
    await adm_mkt(callback)


@admin_router.callback_query(F.data == "adm:maint")
async def adm_maint(callback: CallbackQuery) -> None:
    cur_val = await db.get_setting("maintenance_mode", "0")
    nxt = "1" if cur_val == "0" else "0"
    await db.set_setting("maintenance_mode", nxt)
    state_txt = "مفعّل 🛠️" if nxt == "1" else "متوقف ✅"
    await callback.answer(f"وضع الصيانة الآن: {state_txt}", show_alert=True)
    await admin_home(callback, None)


@admin_router.callback_query(F.data == "adm:broadcast")
async def adm_broadcast(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.broadcast_text)
    if callback.message:
        await callback.message.answer("📢 أرسل نص الرسالة الجماعية ليتم إرسالها لجميع المستخدمين:")
    await callback.answer()


@admin_router.message(AdminStates.broadcast_text)
async def adm_broadcast_send(message: Message, state: FSMContext) -> None:
    text = message.text or ""
    await state.clear()
    if not text.strip() or not message.bot:
        await message.answer("❌ نص فارغ.", reply_markup=admin_panel_kb())
        return
    async with await db.connect() as conn:
        cur = await conn.execute("SELECT user_id FROM users WHERE is_banned = 0")
        users = [int(r["user_id"]) for r in await cur.fetchall()]

    sent = 0
    for uid in users:
        try:
            await message.bot.send_message(chat_id=uid, text=f"📣 <b>إعلان من NOVA STORE</b>\n\n{text}")
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            continue
    await message.answer(f"✅ تم إرسال الرسالة الجماعية إلى <b>{sent}</b> مستخدم.", reply_markup=admin_panel_kb())


@admin_router.callback_query(F.data == "adm:stats")
async def adm_stats(callback: CallbackQuery) -> None:
    async with await db.connect() as conn:
        total_users = (await (await conn.execute("SELECT COUNT(*) as c FROM users")).fetchone())["c"]
        active_users = (await (await conn.execute("SELECT COUNT(*) as c FROM users WHERE is_banned = 0 AND is_verified = 1")).fetchone())["c"]
        vip_users = (await (await conn.execute("SELECT COUNT(*) as c FROM users WHERE is_vip = 1")).fetchone())["c"]
        completed_orders = (await (await conn.execute("SELECT COUNT(*) as c FROM orders WHERE status = 'completed'")).fetchone())["c"]
        pending_orders = (await (await conn.execute("SELECT COUNT(*) as c FROM orders WHERE status = 'pending'")).fetchone())["c"]
        cancelled_orders = (await (await conn.execute("SELECT COUNT(*) as c FROM orders WHERE status IN ('cancelled', 'rejected')")).fetchone())["c"]
        total_sales_pts = (await (await conn.execute("SELECT COALESCE(SUM(total_points), 0) as s FROM orders WHERE status != 'cancelled'")).fetchone())["s"]
        circulating_pts = (await (await conn.execute("SELECT COALESCE(SUM(balance), 0) as s FROM wallets")).fetchone())["s"]

    text = (
        "📊 <b>إحصائيات وتقارير NOVA STORE</b>\n\n"
        f"👥 إجمالي المستخدمين: <b>{total_users}</b>\n"
        f"✅ المستخدمون النشطون/المتحققون: <b>{active_users}</b>\n"
        f"👑 أعضاء VIP: <b>{vip_users}</b>\n"
        f"📦 الطلبات المكتملة: <b>{completed_orders}</b>\n"
        f"⏳ الطلبات المعلقة: <b>{pending_orders}</b>\n"
        f"❌ الطلبات المرفوضة/الملغاة: <b>{cancelled_orders}</b>\n"
        f"💹 إجمالي المبيعات (نقاط): <b>{total_sales_pts}</b>\n"
        f"💰 إجمالي النقاط المتداولة في المحافظ: <b>{circulating_pts}</b>"
    )
    await safe_edit_or_send(callback, text, reply_markup=admin_panel_kb(), answer_cb=True)


# ==============================================================================
# 7. نقطة التشغيل الرئيسية المتوافقة مع Python 3.13 و Railway
# ==============================================================================
async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    await db.init_db()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()

    dp.message.middleware(AccessGuardMiddleware())
    dp.callback_query.middleware(AccessGuardMiddleware())

    dp.include_router(admin_router)
    dp.include_router(user_router)

    logging.info("NOVA STORE bot is starting...")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("NOVA STORE bot stopped.")
