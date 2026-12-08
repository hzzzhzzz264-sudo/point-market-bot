from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import secrets
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from cryptography.fernet import Fernet, InvalidToken

# ==============================================================================
# الإعدادات الأساسية
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9241681663:AAGewOZ0iVaZ78eAawyWlLYCMM7UHP7WWnA").strip()
ADMIN_IDS: set[int] = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "9130883516").split(",")
    if x.strip().isdigit()
}
DB_PATH = Path(os.getenv("DB_PATH", "nova_store.db"))
BACKUP_DIR = Path(os.getenv("BACKUP_DIR", "backups"))
ENCRYPTION_SECRET = os.getenv("ENCRYPTION_KEY", "NOVA-STORE-SECRET-KEY-2026-SECURE").strip()
CAPTCHA_TTL_SECONDS = 180
MAX_REGISTRATION_ATTEMPTS = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("nova_store_singlefile")


# ==============================================================================
# التشفير والأمان والتحقق البشري (CAPTCHA)
# ==============================================================================
def _build_fernet(secret: str) -> Fernet:
    try:
        return Fernet(secret.encode("utf-8"))
    except Exception:
        digest = hashlib.sha256(secret.encode("utf-8")).digest()
        return Fernet(base64.urlsafe_b64encode(digest))


_FERNET = _build_fernet(ENCRYPTION_SECRET)


def encrypt_secret(plain_text: str) -> str:
    return _FERNET.encrypt(plain_text.encode("utf-8")).decode("utf-8")


def decrypt_secret(cipher_text: str) -> str:
    try:
        return _FERNET.decrypt(cipher_text.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("تعذر فك تشفير بيانات التسليم.") from exc


def is_admin(user_id: int | None) -> bool:
    return bool(user_id is not None and user_id in ADMIN_IDS)


class CaptchaChallenge:
    def __init__(
        self,
        challenge_id: str,
        user_id: int,
        question: str,
        options: list[str],
        correct_index: int,
        expires_at: float,
    ) -> None:
        self.challenge_id = challenge_id
        self.user_id = user_id
        self.question = question
        self.options = options
        self.correct_index = correct_index
        self.expires_at = expires_at
        self.used = False


_CHALLENGE_BANK: list[tuple[str, list[str], int]] = [
    ("اختر اللون المرتبط بالنباتات والأشجار الخضراء:", ["الأخضر 🟢", "الأزرق 🔵", "الرمادي ⚪", "البنفسجي 🟣"], 0),
    ("اختر لون السماء الصافية نهارًا:", ["الأحمر 🔴", "الأزرق 🔵", "الأسود ⚫", "الأصفر 🟡"], 1),
    ("ما ناتج جمع 9 + 6 ؟", ["13", "15", "17", "12"], 1),
    ("ما ناتج ضرب 5 × 4 ؟", ["15", "20", "25", "18"], 1),
    ("كم عدد أيام الأسبوع؟", ["5 أيام", "6 أيام", "7 أيام", "8 أيام"], 2),
    ("اختر الرمز الذي يمثل قلبًا أخضر:", ["💚", "💙", "💜", "🤍"], 0),
    ("اختر الرمز الذي يمثل قلبًا أزرق:", ["💙", "💚", "💛", "🖤"], 0),
]

_ACTIVE_CHALLENGES: dict[tuple[int, str], CaptchaChallenge] = {}
_USER_ATTEMPTS: dict[int, list[float]] = {}


def record_attempt(user_id: int) -> int:
    now = time.monotonic()
    attempts = [t for t in _USER_ATTEMPTS.get(user_id, []) if now - t <= 300.0]
    attempts.append(now)
    _USER_ATTEMPTS[user_id] = attempts
    return len(attempts)


def create_challenge(user_id: int) -> CaptchaChallenge:
    for k in [k for k in _ACTIVE_CHALLENGES if k[0] == user_id]:
        _ACTIVE_CHALLENGES.pop(k, None)

    q_text, opts, correct_idx = secrets.choice(_CHALLENGE_BANK)
    indexed = list(enumerate(opts))
    secrets.SystemRandom().shuffle(indexed)
    shuffled_opts = [item[1] for item in indexed]
    new_correct_idx = next(i for i, (orig_i, _) in enumerate(indexed) if orig_i == correct_idx)

    ch = CaptchaChallenge(
        challenge_id=uuid.uuid4().hex[:12],
        user_id=user_id,
        question=q_text,
        options=shuffled_opts,
        correct_index=new_correct_idx,
        expires_at=time.monotonic() + CAPTCHA_TTL_SECONDS,
    )
    _ACTIVE_CHALLENGES[(user_id, ch.challenge_id)] = ch
    return ch


def verify_challenge(user_id: int, challenge_id: str, chosen_index: int) -> tuple[bool, str]:
    key = (user_id, challenge_id)
    ch = _ACTIVE_CHALLENGES.get(key)
    if not ch:
        return False, "التحدي غير موجود أو انتهى. اطلب تحديًا جديدًا."
    if ch.used:
        _ACTIVE_CHALLENGES.pop(key, None)
        return False, "تم استخدام هذا التحدي مسبقًا ولا يمكن إعادة استخدامه."

    ch.used = True
    _ACTIVE_CHALLENGES.pop(key, None)

    if time.monotonic() > ch.expires_at:
        return False, "انتهت صلاحية التحدي الزمنية. جرّب تحديًا جديدًا."
    if chosen_index != ch.correct_index:
        return False, "الإجابة غير صحيحة. تم إنشاء تحدٍ جديد."
    return True, "تم التحقق البشري بنجاح."


# ==============================================================================
# قاعدة البيانات (SQLite) والمعاملات الآمنة
# ==============================================================================
_DB_LOCK = asyncio.Lock()

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 8000;

CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    full_name TEXT NOT NULL,
    points INTEGER NOT NULL DEFAULT 0 CHECK (points >= 0),
    referred_by INTEGER,
    referral_points_earned INTEGER NOT NULL DEFAULT 0,
    captcha_passed INTEGER NOT NULL DEFAULT 0,
    is_banned INTEGER NOT NULL DEFAULT 0,
    risk_score INTEGER NOT NULL DEFAULT 0,
    temp_restricted_until TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_active TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (referred_by) REFERENCES users(user_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    photo_file_id TEXT,
    price_points INTEGER NOT NULL CHECK (price_points >= 0),
    delivery_type TEXT NOT NULL CHECK (delivery_type IN ('auto', 'manual')),
    manual_contact TEXT,
    max_sales INTEGER NOT NULL DEFAULT 0 CHECK (max_sales >= 0),
    sales_count INTEGER NOT NULL DEFAULT 0 CHECK (sales_count >= 0),
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS inventory_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL,
    encrypted_payload TEXT NOT NULL,
    is_sold INTEGER NOT NULL DEFAULT 0,
    sold_to_user_id INTEGER,
    order_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    sold_at TEXT,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
    FOREIGN KEY (sold_to_user_id) REFERENCES users(user_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_code TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    product_name TEXT NOT NULL,
    price_points INTEGER NOT NULL,
    delivery_type TEXT NOT NULL CHECK (delivery_type IN ('auto', 'manual')),
    delivered_data_enc TEXT,
    status TEXT NOT NULL DEFAULT 'completed',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS referrals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referrer_id INTEGER NOT NULL,
    referred_id INTEGER NOT NULL UNIQUE,
    reward_points INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'completed',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (referrer_id) REFERENCES users(user_id) ON DELETE CASCADE,
    FOREIGN KEY (referred_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS coupons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    reward_points INTEGER NOT NULL CHECK (reward_points > 0),
    max_uses INTEGER NOT NULL DEFAULT 1 CHECK (max_uses > 0),
    used_count INTEGER NOT NULL DEFAULT 0 CHECK (used_count >= 0),
    expires_at TEXT,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS coupon_redemptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coupon_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    points_awarded INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (coupon_id, user_id),
    FOREIGN KEY (coupon_id) REFERENCES coupons(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    invite_link TEXT NOT NULL,
    reward_points INTEGER NOT NULL CHECK (reward_points > 0),
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS task_completions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    points_awarded INTEGER NOT NULL,
    completed_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (task_id, user_id),
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS force_sub_channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    chat_id TEXT NOT NULL UNIQUE,
    invite_link TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id INTEGER,
    action TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS bot_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


async def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA_SQL)
        defaults = {
            "referral_reward": "25",
            "maintenance_mode": "0",
            "welcome_message": "أهلاً بك في NOVA STORE 💎 متجرك المتكامل للنقاط والمنتجات الرقمية.",
            "support_contact": "@NovaStoreSupport",
        }
        for k, v in defaults.items():
            await db.execute(
                "INSERT OR IGNORE INTO bot_settings (key, value) VALUES (?, ?)",
                (k, v),
            )
        await db.commit()


@asynccontextmanager
async def get_db():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON;")
        await db.execute("PRAGMA busy_timeout = 8000;")
        yield db


@asynccontextmanager
async def write_transaction():
    async with _DB_LOCK:
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA foreign_keys = ON;")
            await db.execute("PRAGMA busy_timeout = 8000;")
            await db.execute("BEGIN IMMEDIATE;")
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise


async def get_setting(key: str, default: str = "") -> str:
    async with get_db() as db:
        cur = await db.execute("SELECT value FROM bot_settings WHERE key = ?", (key,))
        row = await cur.fetchone()
        return str(row["value"]) if row else default


async def set_setting(key: str, value: str) -> None:
    async with write_transaction() as db:
        await db.execute(
            """
            INSERT INTO bot_settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )


async def create_backup() -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = BACKUP_DIR / f"nova_store_backup_{stamp}.db"
    async with _DB_LOCK:
        async with aiosqlite.connect(DB_PATH) as src:
            await src.execute("PRAGMA wal_checkpoint(FULL);")
        shutil.copy2(DB_PATH, dest)
    return dest


# ==============================================================================
# عمليات المستخدمين والإحالات والأكواد والمهام والمنتجات والطلبات
# ==============================================================================
async def ensure_user(
    user_id: int,
    username: str | None,
    full_name: str,
    referrer_id: int | None = None,
) -> dict[str, Any]:
    clean_name = (full_name or "مستخدم").strip()[:120]
    clean_username = username.strip() if username else None
    async with write_transaction() as db:
        cur = await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        existing = await cur.fetchone()
        if existing:
            await db.execute(
                "UPDATE users SET username = ?, full_name = ?, last_active = datetime('now') WHERE user_id = ?",
                (clean_username, clean_name, user_id),
            )
            row = await (await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))).fetchone()
            return dict(row)

        valid_ref: int | None = None
        if referrer_id and referrer_id != user_id:
            ref_row = await (
                await db.execute("SELECT user_id, is_banned FROM users WHERE user_id = ?", (referrer_id,))
            ).fetchone()
            if ref_row and not ref_row["is_banned"]:
                valid_ref = referrer_id

        await db.execute(
            """
            INSERT INTO users (user_id, username, full_name, referred_by, captcha_passed)
            VALUES (?, ?, ?, ?, 0)
            """,
            (user_id, clean_username, clean_name, valid_ref),
        )
        row = await (await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))).fetchone()
        return dict(row)


async def get_user(user_id: int) -> dict[str, Any] | None:
    async with get_db() as db:
        row = await (await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))).fetchone()
        return dict(row) if row else None


async def mark_captcha_passed(user_id: int) -> None:
    async with write_transaction() as db:
        await db.execute(
            "UPDATE users SET captcha_passed = 1, last_active = datetime('now') WHERE user_id = ?",
            (user_id,),
        )


async def adjust_points(
    user_id: int, delta: int, actor_id: int | None = None, reason: str = ""
) -> tuple[bool, str, int]:
    async with write_transaction() as db:
        row = await (await db.execute("SELECT points FROM users WHERE user_id = ?", (user_id,))).fetchone()
        if not row:
            return False, "المستخدم غير موجود.", 0
        current = int(row["points"])
        new_val = current + delta
        if new_val < 0:
            return False, f"الرصيد غير كافٍ. الرصيد الحالي: {current} نقطة.", current
        await db.execute(
            "UPDATE users SET points = ?, last_active = datetime('now') WHERE user_id = ?",
            (new_val, user_id),
        )
        await db.execute(
            "INSERT INTO audit_logs (actor_id, action, details) VALUES (?, ?, ?)",
            (actor_id, "ADJUST_POINTS", f"user={user_id}, delta={delta}, reason={reason}"),
        )
        return True, "تم تحديث النقاط بنجاح.", new_val


async def set_ban_status(user_id: int, banned: bool, actor_id: int) -> bool:
    async with write_transaction() as db:
        if not await (await db.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))).fetchone():
            return False
        await db.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (1 if banned else 0, user_id))
        await db.execute(
            "INSERT INTO audit_logs (actor_id, action, details) VALUES (?, ?, ?)",
            (actor_id, "BAN_USER" if banned else "UNBAN_USER", f"target={user_id}"),
        )
        return True


async def apply_temp_restriction(user_id: int, minutes: int = 15) -> None:
    until_str = (datetime.utcnow() + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    async with write_transaction() as db:
        await db.execute(
            "UPDATE users SET risk_score = risk_score + 2, temp_restricted_until = ? WHERE user_id = ?",
            (until_str, user_id),
        )


async def is_temp_restricted(user_id: int) -> tuple[bool, str | None]:
    async with get_db() as db:
        row = await (
            await db.execute("SELECT temp_restricted_until FROM users WHERE user_id = ?", (user_id,))
        ).fetchone()
        if not row or not row["temp_restricted_until"]:
            return False, None
        until_str = str(row["temp_restricted_until"])
        if until_str > datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"):
            return True, until_str
        return False, None


async def award_referral_if_eligible(referred_user_id: int) -> tuple[bool, int | None, int]:
    reward_str = await get_setting("referral_reward", "25")
    reward = int(reward_str) if reward_str.isdigit() else 25
    async with write_transaction() as db:
        u_row = await (
            await db.execute("SELECT user_id, referred_by, is_banned FROM users WHERE user_id = ?", (referred_user_id,))
        ).fetchone()
        if not u_row or u_row["is_banned"] or not u_row["referred_by"]:
            return False, None, 0

        referrer_id = int(u_row["referred_by"])
        if referrer_id == referred_user_id:
            return False, None, 0

        if await (await db.execute("SELECT id FROM referrals WHERE referred_id = ?", (referred_user_id,))).fetchone():
            return False, referrer_id, 0

        ref_user = await (
            await db.execute("SELECT user_id, is_banned FROM users WHERE user_id = ?", (referrer_id,))
        ).fetchone()
        if not ref_user or ref_user["is_banned"]:
            return False, referrer_id, 0

        await db.execute(
            "INSERT INTO referrals (referrer_id, referred_id, reward_points, status) VALUES (?, ?, ?, 'completed')",
            (referrer_id, referred_user_id, reward),
        )
        if reward > 0:
            await db.execute(
                """
                UPDATE users
                SET points = points + ?, referral_points_earned = referral_points_earned + ?
                WHERE user_id = ?
                """,
                (reward, reward, referrer_id),
            )
        await db.execute(
            "INSERT INTO audit_logs (actor_id, action, details) VALUES (?, ?, ?)",
            (referred_user_id, "REFERRAL_REWARD", f"referrer={referrer_id}, reward={reward}"),
        )
        return True, referrer_id, reward


async def get_referral_stats(user_id: int) -> dict[str, int]:
    async with get_db() as db:
        row = await (
            await db.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(reward_points), 0) AS s FROM referrals WHERE referrer_id = ?",
                (user_id,),
            )
        ).fetchone()
        return {"ref_count": int(row["c"]), "ref_points": int(row["s"])}


async def list_categories(include_inactive: bool = False) -> list[dict[str, Any]]:
    async with get_db() as db:
        sql = (
            "SELECT * FROM categories ORDER BY sort_order ASC, id ASC"
            if include_inactive
            else "SELECT * FROM categories WHERE is_active = 1 ORDER BY sort_order ASC, id ASC"
        )
        return [dict(r) for r in await (await db.execute(sql)).fetchall()]


async def get_category(category_id: int) -> dict[str, Any] | None:
    async with get_db() as db:
        row = await (await db.execute("SELECT * FROM categories WHERE id = ?", (category_id,))).fetchone()
        return dict(row) if row else None


async def create_category(name: str, description: str = "") -> tuple[bool, str]:
    clean = name.strip()
    if not clean:
        return False, "اسم القسم فارغ."
    try:
        async with write_transaction() as db:
            await db.execute("INSERT INTO categories (name, description, is_active) VALUES (?, ?, 1)", (clean, description))
        return True, "تم إنشاء القسم بنجاح."
    except Exception:
        return False, "القسم موجود مسبقًا."


async def rename_category(category_id: int, new_name: str) -> tuple[bool, str]:
    clean = new_name.strip()
    if not clean:
        return False, "الاسم الجديد غير صالح."
    try:
        async with write_transaction() as db:
            cur = await db.execute("UPDATE categories SET name = ? WHERE id = ?", (clean, category_id))
            if cur.rowcount == 0:
                return False, "القسم غير موجود."
        return True, "تم تعديل اسم القسم."
    except Exception:
        return False, "الاسم مستخدم بالفعل."


async def delete_category(category_id: int) -> tuple[bool, str]:
    async with write_transaction() as db:
        cur = await db.execute("DELETE FROM categories WHERE id = ?", (category_id,))
        if cur.rowcount == 0:
            return False, "القسم غير موجود."
    return True, "تم حذف القسم."


async def list_products_by_category(category_id: int) -> list[dict[str, Any]]:
    async with get_db() as db:
        cur = await db.execute(
            """
            SELECT p.*,
                   (SELECT COUNT(*) FROM inventory_items i WHERE i.product_id = p.id AND i.is_sold = 0) AS stock_count
            FROM products p
            WHERE p.category_id = ?
            ORDER BY p.id DESC
            """,
            (category_id,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
    visible: list[dict[str, Any]] = []
    for p in rows:
        if not p["is_active"]:
            continue
        if int(p["max_sales"]) > 0 and int(p["sales_count"]) >= int(p["max_sales"]):
            continue
        if p["delivery_type"] == "auto" and int(p["stock_count"]) <= 0:
            continue
        visible.append(p)
    return visible


async def get_product(product_id: int) -> dict[str, Any] | None:
    async with get_db() as db:
        row = await (
            await db.execute(
                """
                SELECT p.*, c.name AS category_name,
                       (SELECT COUNT(*) FROM inventory_items i WHERE i.product_id = p.id AND i.is_sold = 0) AS stock_count
                FROM products p
                JOIN categories c ON c.id = p.category_id
                WHERE p.id = ?
                """,
                (product_id,),
            )
        ).fetchone()
        return dict(row) if row else None


async def create_product(
    category_id: int,
    name: str,
    description: str,
    price_points: int,
    delivery_type: str,
    manual_contact: str | None = None,
    photo_file_id: str | None = None,
    max_sales: int = 0,
) -> tuple[bool, str, int | None]:
    if delivery_type not in ("auto", "manual"):
        return False, "طريقة التسليم يجب أن تكون auto أو manual.", None
    async with write_transaction() as db:
        if not await (await db.execute("SELECT id FROM categories WHERE id = ?", (category_id,))).fetchone():
            return False, "القسم غير موجود.", None
        cur = await db.execute(
            """
            INSERT INTO products (
                category_id, name, description, photo_file_id, price_points,
                delivery_type, manual_contact, max_sales, sales_count, is_active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1)
            """,
            (
                category_id,
                name.strip(),
                description.strip(),
                photo_file_id,
                price_points,
                delivery_type,
                manual_contact.strip() if manual_contact else None,
                max_sales,
            ),
        )
        return True, "تمت إضافة المنتج بنجاح.", int(cur.lastrowid)


async def delete_product(product_id: int) -> tuple[bool, str]:
    async with write_transaction() as db:
        try:
            cur = await db.execute("DELETE FROM products WHERE id = ?", (product_id,))
            if cur.rowcount == 0:
                return False, "المنتج غير موجود."
            return True, "تم حذف المنتج."
        except Exception:
            await db.execute("UPDATE products SET is_active = 0 WHERE id = ?", (product_id,))
            return True, "المنتج مرتبط بطلبات سابقة؛ تم إيقافه وإخفاؤه."


async def add_inventory_items(product_id: int, raw_items: list[str], actor_id: int) -> tuple[bool, str]:
    clean = [x.strip() for x in raw_items if x.strip()]
    if not clean:
        return False, "لا توجد عناصر صالحة."
    async with write_transaction() as db:
        if not await (await db.execute("SELECT id FROM products WHERE id = ?", (product_id,))).fetchone():
            return False, "المنتج غير موجود."
        for item in clean:
            await db.execute(
                "INSERT INTO inventory_items (product_id, encrypted_payload, is_sold) VALUES (?, ?, 0)",
                (product_id, encrypt_secret(item)),
            )
        await db.execute(
            "INSERT INTO audit_logs (actor_id, action, details) VALUES (?, ?, ?)",
            (actor_id, "STOCK_ADDED", f"product_id={product_id}, count={len(clean)}"),
        )
    return True, f"تمت إضافة {len(clean)} عنصر مشفر بنجاح."


async def execute_purchase(user_id: int, product_id: int) -> dict[str, Any]:
    async with write_transaction() as db:
        user = await (await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))).fetchone()
        if not user:
            return {"ok": False, "error": "الحساب غير موجود."}
        if user["is_banned"]:
            return {"ok": False, "error": "الحساب محظور."}

        prod = await (
            await db.execute(
                """
                SELECT p.*, c.is_active AS category_active
                FROM products p JOIN categories c ON c.id = p.category_id
                WHERE p.id = ?
                """,
                (product_id,),
            )
        ).fetchone()
        if not prod or not prod["is_active"] or not prod["category_active"]:
            return {"ok": False, "error": "المنتج غير متاح."}

        max_sales = int(prod["max_sales"])
        sales_count = int(prod["sales_count"])
        if max_sales > 0 and sales_count >= max_sales:
            await db.execute("UPDATE products SET is_active = 0 WHERE id = ?", (product_id,))
            return {"ok": False, "error": "تم الوصول إلى الحد الأقصى لمبيعات المنتج."}

        price = int(prod["price_points"])
        balance = int(user["points"])
        if balance < price:
            return {"ok": False, "error": f"رصيدك غير كافٍ ({balance}/{price} نقطة)."}

        delivery_type = str(prod["delivery_type"])
        reserved_item_id: int | None = None
        delivered_plain: str | None = None
        delivered_enc: str | None = None

        if delivery_type == "auto":
            inv = await (
                await db.execute(
                    """
                    SELECT id, encrypted_payload FROM inventory_items
                    WHERE product_id = ? AND is_sold = 0
                    ORDER BY id ASC LIMIT 1
                    """,
                    (product_id,),
                )
            ).fetchone()
            if not inv:
                return {"ok": False, "error": "نفد مخزون هذا المنتج."}
            reserved_item_id = int(inv["id"])
            delivered_enc = str(inv["encrypted_payload"])
            delivered_plain = decrypt_secret(delivered_enc)
            upd = await db.execute(
                "UPDATE inventory_items SET is_sold = 1, sold_to_user_id = ?, sold_at = datetime('now') WHERE id = ? AND is_sold = 0",
                (user_id, reserved_item_id),
            )
            if upd.rowcount != 1:
                raise RuntimeError("Inventory conflict")
        else:
            contact = prod["manual_contact"] or "تواصل مع الإدارة"
            delivered_plain = f"تواصل لإتمام التسليم اليدوي: {contact}"
            delivered_enc = encrypt_secret(delivered_plain)

        upd_u = await db.execute(
            "UPDATE users SET points = points - ?, last_active = datetime('now') WHERE user_id = ? AND points >= ?",
            (price, user_id, price),
        )
        if upd_u.rowcount != 1:
            raise RuntimeError("Balance debit failed")

        new_sales = sales_count + 1
        new_active = 0 if (max_sales > 0 and new_sales >= max_sales) else int(prod["is_active"])
        await db.execute("UPDATE products SET sales_count = ?, is_active = ? WHERE id = ?", (new_sales, new_active, product_id))

        order_code = f"NV-{uuid.uuid4().hex[:8].upper()}"
        ord_cur = await db.execute(
            """
            INSERT INTO orders (
                order_code, user_id, product_id, product_name,
                price_points, delivery_type, delivered_data_enc, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'completed')
            """,
            (order_code, user_id, product_id, str(prod["name"]), price, delivery_type, delivered_enc),
        )
        order_id = int(ord_cur.lastrowid)
        if reserved_item_id is not None:
            await db.execute("UPDATE inventory_items SET order_id = ? WHERE id = ?", (order_id, reserved_item_id))

        await db.execute(
            "INSERT INTO audit_logs (actor_id, action, details) VALUES (?, ?, ?)",
            (user_id, "ORDER_COMPLETED", f"order={order_code}, product_id={product_id}, price={price}"),
        )

        rem = await (
            await db.execute("SELECT COUNT(*) AS c FROM inventory_items WHERE product_id = ? AND is_sold = 0", (product_id,))
        ).fetchone()

        return {
            "ok": True,
            "order_code": order_code,
            "product_name": str(prod["name"]),
            "price_points": price,
            "delivery_type": delivery_type,
            "manual_contact": prod["manual_contact"],
            "delivered_plain": delivered_plain,
            "remaining_stock": int(rem["c"]),
            "new_balance": balance - price,
        }


async def get_user_orders(user_id: int) -> list[dict[str, Any]]:
    async with get_db() as db:
        cur = await db.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT 15", (user_id,))
        out = []
        for r in await cur.fetchall():
            d = dict(r)
            if d.get("delivered_data_enc"):
                try:
                    d["delivered_plain"] = decrypt_secret(d["delivered_data_enc"])
                except Exception:
                    d["delivered_plain"] = "[تعذر فك التشفير]"
            else:
                d["delivered_plain"] = ""
            out.append(d)
        return out


async def create_coupon(code: str, reward: int, max_uses: int, expires_at: str | None = None) -> tuple[bool, str]:
    clean = code.strip().upper()
    if len(clean) < 3 or reward <= 0 or max_uses <= 0:
        return False, "بيانات الكود غير صالحة."
    try:
        async with write_transaction() as db:
            await db.execute(
                "INSERT INTO coupons (code, reward_points, max_uses, used_count, expires_at, is_active) VALUES (?, ?, ?, 0, ?, 1)",
                (clean, reward, max_uses, expires_at),
            )
        return True, f"تم إنشاء الكود {clean}."
    except Exception:
        return False, "الكود موجود مسبقًا."


async def toggle_coupon(coupon_id: int) -> tuple[bool, str]:
    async with write_transaction() as db:
        row = await (await db.execute("SELECT is_active, code FROM coupons WHERE id = ?", (coupon_id,))).fetchone()
        if not row:
            return False, "الكود غير موجود."
        ns = 0 if row["is_active"] else 1
        await db.execute("UPDATE coupons SET is_active = ? WHERE id = ?", (ns, coupon_id))
        return True, f"حالة الكود {row['code']}: {'مفعّل' if ns else 'متوقف'}."


async def redeem_coupon(user_id: int, code: str) -> tuple[bool, str]:
    clean = code.strip().upper()
    async with write_transaction() as db:
        c = await (await db.execute("SELECT * FROM coupons WHERE code = ?", (clean,))).fetchone()
        if not c:
            return False, "الكود غير صحيح."
        if not c["is_active"]:
            return False, "الكود متوقف حاليًا."
        if c["expires_at"]:
            exp = await (
                await db.execute("SELECT CASE WHEN datetime('now') > datetime(?) THEN 1 ELSE 0 END AS e", (c["expires_at"],))
            ).fetchone()
            if exp and exp["e"]:
                return False, "انتهت صلاحية الكود."
        if int(c["used_count"]) >= int(c["max_uses"]):
            return False, "تم استنفاد عدد استخدامات الكود."
        if await (
            await db.execute("SELECT id FROM coupon_redemptions WHERE coupon_id = ? AND user_id = ?", (c["id"], user_id))
        ).fetchone():
            return False, "لقد استخدمت هذا الكود مسبقًا."

        reward = int(c["reward_points"])
        await db.execute(
            "INSERT INTO coupon_redemptions (coupon_id, user_id, points_awarded) VALUES (?, ?, ?)",
            (c["id"], user_id, reward),
        )
        await db.execute("UPDATE coupons SET used_count = used_count + 1 WHERE id = ?", (c["id"],))
        await db.execute("UPDATE users SET points = points + ? WHERE user_id = ?", (reward, user_id))
        await db.execute(
            "INSERT INTO audit_logs (actor_id, action, details) VALUES (?, ?, ?)",
            (user_id, "REDEEM_COUPON", f"code={clean}, points={reward}"),
        )
        return True, f"تمت إضافة {reward} نقطة بنجاح عبر الكود {clean}! 🎉"


async def create_task(title: str, chat_id: str, invite_link: str, reward: int) -> tuple[bool, str]:
    if reward <= 0:
        return False, "النقاط يجب أن تكون أكبر من صفر."
    async with write_transaction() as db:
        await db.execute(
            "INSERT INTO tasks (title, chat_id, invite_link, reward_points, is_active) VALUES (?, ?, ?, ?, 1)",
            (title.strip(), chat_id.strip(), invite_link.strip(), reward),
        )
    return True, "تمت إضافة المهمة."


async def list_tasks(include_inactive: bool = False) -> list[dict[str, Any]]:
    async with get_db() as db:
        sql = "SELECT * FROM tasks ORDER BY id DESC" if include_inactive else "SELECT * FROM tasks WHERE is_active = 1 ORDER BY id DESC"
        return [dict(r) for r in await (await db.execute(sql)).fetchall()]


async def get_task(task_id: int) -> dict[str, Any] | None:
    async with get_db() as db:
        row = await (await db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))).fetchone()
        return dict(row) if row else None


async def delete_task(task_id: int) -> tuple[bool, str]:
    async with write_transaction() as db:
        cur = await db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return (True, "تم حذف المهمة.") if cur.rowcount else (False, "المهمة غير موجودة.")


async def claim_task_reward(task_id: int, user_id: int) -> tuple[bool, str]:
    async with write_transaction() as db:
        t = await (await db.execute("SELECT * FROM tasks WHERE id = ? AND is_active = 1", (task_id,))).fetchone()
        if not t:
            return False, "المهمة غير متاحة."
        if await (
            await db.execute("SELECT id FROM task_completions WHERE task_id = ? AND user_id = ?", (task_id, user_id))
        ).fetchone():
            return False, "لقد حصلت على مكافأة هذه المهمة مسبقًا."
        reward = int(t["reward_points"])
        await db.execute(
            "INSERT INTO task_completions (task_id, user_id, points_awarded) VALUES (?, ?, ?)",
            (task_id, user_id, reward),
        )
        await db.execute("UPDATE users SET points = points + ? WHERE user_id = ?", (reward, user_id))
        await db.execute(
            "INSERT INTO audit_logs (actor_id, action, details) VALUES (?, ?, ?)",
            (user_id, "TASK_COMPLETED", f"task_id={task_id}, points={reward}"),
        )
        return True, f"تم التحقق وحصلت على {reward} نقطة! ✅"


async def add_force_sub(title: str, chat_id: str, invite_link: str) -> tuple[bool, str]:
    try:
        async with write_transaction() as db:
            await db.execute(
                "INSERT INTO force_sub_channels (title, chat_id, invite_link, is_active) VALUES (?, ?, ?, 1)",
                (title.strip(), chat_id.strip(), invite_link.strip()),
            )
        return True, "تمت إضافة جهة الاشتراك الإجباري."
    except Exception:
        return False, "مضافة مسبقًا."


async def list_force_sub(include_inactive: bool = False) -> list[dict[str, Any]]:
    async with get_db() as db:
        sql = (
            "SELECT * FROM force_sub_channels ORDER BY id DESC"
            if include_inactive
            else "SELECT * FROM force_sub_channels WHERE is_active = 1 ORDER BY id ASC"
        )
        return [dict(r) for r in await (await db.execute(sql)).fetchall()]


async def delete_force_sub(sub_id: int) -> tuple[bool, str]:
    async with write_transaction() as db:
        cur = await db.execute("DELETE FROM force_sub_channels WHERE id = ?", (sub_id,))
        return (True, "تم الحذف.") if cur.rowcount else (False, "غير موجود.")


async def get_stats() -> dict[str, Any]:
    async with get_db() as db:
        total_users = (await (await db.execute("SELECT COUNT(*) AS c FROM users")).fetchone())["c"]
        new_users = (await (await db.execute("SELECT COUNT(*) AS c FROM users WHERE created_at >= datetime('now', '-1 day')")).fetchone())["c"]
        active_users = (await (await db.execute("SELECT COUNT(*) AS c FROM users WHERE last_active >= datetime('now', '-1 day')")).fetchone())["c"]
        total_points = (await (await db.execute("SELECT COALESCE(SUM(points), 0) AS s FROM users")).fetchone())["s"]
        total_spent = (await (await db.execute("SELECT COALESCE(SUM(price_points), 0) AS s FROM orders WHERE status = 'completed'")).fetchone())["s"]
        orders_cnt = (await (await db.execute("SELECT COUNT(*) AS c FROM orders WHERE status = 'completed'")).fetchone())["c"]
        avail_prods = (
            await (
                await db.execute(
                    """
                    SELECT COUNT(*) AS c FROM products p JOIN categories c ON c.id = p.category_id
                    WHERE p.is_active = 1 AND c.is_active = 1 AND (p.max_sales = 0 OR p.sales_count < p.max_sales)
                    """
                )
            ).fetchone()
        )["c"]
        top_rows = await (
            await db.execute(
                """
                SELECT product_name, COUNT(*) AS cnt, SUM(price_points) AS pts
                FROM orders WHERE status = 'completed'
                GROUP BY product_name ORDER BY cnt DESC LIMIT 5
                """
            )
        ).fetchall()
        ref_cnt = (await (await db.execute("SELECT COUNT(*) AS c FROM referrals")).fetchone())["c"]
        task_pts = (await (await db.execute("SELECT COALESCE(SUM(points_awarded), 0) AS s FROM task_completions")).fetchone())["s"]
        coupon_pts = (await (await db.execute("SELECT COALESCE(SUM(points_awarded), 0) AS s FROM coupon_redemptions")).fetchone())["s"]
    return {
        "total_users": int(total_users),
        "new_users": int(new_users),
        "active_users": int(active_users),
        "total_points": int(total_points),
        "total_spent": int(total_spent),
        "orders_cnt": int(orders_cnt),
        "avail_prods": int(avail_prods),
        "top_products": [dict(r) for r in top_rows],
        "ref_cnt": int(ref_cnt),
        "task_pts": int(task_pts),
        "coupon_pts": int(coupon_pts),
    }


async def check_force_subs(bot: Bot, user_id: int) -> list[dict[str, Any]]:
    channels = await list_force_sub(include_inactive=False)
    missing: list[dict[str, Any]] = []
    for ch in channels:
        raw = str(ch["chat_id"]).strip()
        target: int | str = int(raw) if raw.lstrip("-").isdigit() else raw
        try:
            member = await bot.get_chat_member(chat_id=target, user_id=user_id)
            if getattr(member, "status", "") in ("left", "kicked"):
                missing.append(ch)
        except Exception:
            missing.append(ch)
    return missing


# ==============================================================================
# لوحات المفاتيح
# ==============================================================================
def main_menu_kb(categories: list[dict[str, Any]], user_is_admin: bool) -> ReplyKeyboardMarkup:
    b = ReplyKeyboardBuilder()
    b.row(KeyboardButton(text="🛍️ المتجر"), KeyboardButton(text="👤 حسابي"))
    b.row(KeyboardButton(text="💰 رصيدي من النقاط"), KeyboardButton(text="🎁 الإحالة"))
    b.row(KeyboardButton(text="📋 المهام"), KeyboardButton(text="🎟️ أكواد النقاط"))
    b.row(KeyboardButton(text="🛒 مشترياتي"), KeyboardButton(text="📞 الدعم والتواصل"))
    row_cats: list[KeyboardButton] = []
    for c in categories:
        row_cats.append(KeyboardButton(text=f"📂 {c['name']}"))
        if len(row_cats) == 2:
            b.row(*row_cats)
            row_cats = []
    if row_cats:
        b.row(*row_cats)
    if user_is_admin:
        b.row(KeyboardButton(text="🛡️ لوحة تحكم المالك"))
    return b.as_markup(resize_keyboard=True)


def captcha_kb(ch: CaptchaChallenge) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for i, opt in enumerate(ch.options):
        b.row(InlineKeyboardButton(text=opt, callback_data=f"cap:{ch.challenge_id}:{i}"))
    b.row(InlineKeyboardButton(text="🔄 تحدٍ جديد", callback_data="cap:refresh:0"))
    return b.as_markup()


def force_sub_kb(missing: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for ch in missing:
        b.row(InlineKeyboardButton(text=f"🔹 اشتراك: {ch['title']}", url=ch["invite_link"]))
    b.row(InlineKeyboardButton(text="✅ تحقق من الاشتراك", callback_data="check_fsub"))
    return b.as_markup()


def admin_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    items = [
        ("1️⃣ الأقسام", "adm:cats"),
        ("2️⃣ المنتجات", "adm:prods"),
        ("3️⃣ المخزون", "adm:stock"),
        ("4️⃣ الطلبات", "adm:orders"),
        ("5️⃣ المستخدمون", "adm:users"),
        ("6️⃣ تعديل النقاط", "adm:points"),
        ("7️⃣ أكواد النقاط", "adm:coupons"),
        ("8️⃣ الإحالات", "adm:refs"),
        ("9️⃣ المهام", "adm:tasks"),
        ("🔟 الاشتراك الإجباري", "adm:fsub"),
        ("1️⃣1️⃣ الإحصائيات", "adm:stats"),
        ("1️⃣2️⃣ إشعار جماعي", "adm:bcast"),
        ("1️⃣3️⃣ حظر/فك حظر", "adm:ban"),
        ("1️⃣4️⃣ وضع الصيانة", "adm:maint"),
        ("1️⃣5️⃣ رسالة الترحيب", "adm:welcome"),
        ("1️⃣6️⃣ السجل والنسخ", "adm:logs"),
    ]
    for label, cb in items:
        b.add(InlineKeyboardButton(text=label, callback_data=cb))
    b.adjust(2)
    return b.as_markup()


def back_admin_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 لوحة التحكم", callback_data="adm:home")]])


# ==============================================================================
# حالات FSM والمعالجات (Handlers)
# ==============================================================================
class UserStates(StatesGroup):
    waiting_coupon = State()


class AdminStates(StatesGroup):
    cat_action = State()
    prod_action = State()
    stock_action = State()
    points_action = State()
    coupon_action = State()
    ref_reward = State()
    task_action = State()
    fsub_action = State()
    broadcast_msg = State()
    ban_action = State()
    welcome_msg = State()


router = Router()
_PURCHASE_LOCKS: dict[int, asyncio.Lock] = {}


async def send_menu(bot: Bot, chat_id: int, user_id: int, text: str | None = None) -> None:
    cats = await list_categories(include_inactive=False)
    msg = text or await get_setting("welcome_message", "أهلاً بك في NOVA STORE 💎")
    await bot.send_message(chat_id=chat_id, text=msg, reply_markup=main_menu_kb(cats, is_admin(user_id)))


async def guard_access(target: Message | CallbackQuery, bot: Bot) -> bool:
    u_obj = target.from_user
    if not u_obj:
        return False
    uid = u_obj.id
    user = await ensure_user(uid, u_obj.username, u_obj.full_name)
    if user["is_banned"] and not is_admin(uid):
        t = "🚫 حسابك محظور."
        if isinstance(target, CallbackQuery):
            await target.answer(t, show_alert=True)
        else:
            await target.answer(t)
        return False
    if await get_setting("maintenance_mode", "0") == "1" and not is_admin(uid):
        t = "🛠️ البوت في وضع الصيانة حاليًا."
        if isinstance(target, CallbackQuery):
            await target.answer(t, show_alert=True)
        else:
            await target.answer(t)
        return False
    if not user["captcha_passed"] and not is_admin(uid):
        ch = create_challenge(uid)
        txt = f"🛡️ أكمل التحقق البشري أولًا:\n<b>{ch.question}</b>"
        if isinstance(target, CallbackQuery):
            await target.message.answer(txt, reply_markup=captcha_kb(ch))
            await target.answer()
        else:
            await target.answer(txt, reply_markup=captcha_kb(ch))
        return False
    missing = await check_force_subs(bot, uid)
    if missing and not is_admin(uid):
        txt = "📢 يرجى الاشتراك في القنوات/المجموعات المطلوبة أولًا:"
        if isinstance(target, CallbackQuery):
            await target.message.answer(txt, reply_markup=force_sub_kb(missing))
            await target.answer()
        else:
            await target.answer(txt, reply_markup=force_sub_kb(missing))
        return False
    return True


@router.message(CommandStart())
async def on_start(message: Message, bot: Bot) -> None:
    if not message.from_user:
        return
    uid = message.from_user.id
    if record_attempt(uid) > MAX_REGISTRATION_ATTEMPTS and not is_admin(uid):
        await apply_temp_restriction(uid, minutes=15)
        await message.answer("⚠️ محاولات متكررة؛ تم تطبيق قيد مؤقت لمدة 15 دقيقة.")
        return

    restricted, until = await is_temp_restricted(uid)
    if restricted and not is_admin(uid):
        await message.answer(f"⏳ حسابك مقيد مؤقتًا حتى: <code>{until}</code>")
        return

    ref_id: int | None = None
    if message.text:
        parts = message.text.strip().split(maxsplit=1)
        if len(parts) == 2 and parts[1].startswith("ref_") and parts[1][4:].isdigit():
            ref_id = int(parts[1][4:])

    user = await ensure_user(uid, message.from_user.username, message.from_user.full_name, ref_id)
    if user["is_banned"] and not is_admin(uid):
        await message.answer("🚫 تم حظر حسابك.")
        return
    if await get_setting("maintenance_mode", "0") == "1" and not is_admin(uid):
        await message.answer("🛠️ البوت في وضع الصيانة.")
        return

    if not user["captcha_passed"] and not is_admin(uid):
        ch = create_challenge(uid)
        await message.answer(
            f"🛡️ <b>التحقق البشري (CAPTCHA)</b>\n\n<b>{ch.question}</b>",
            reply_markup=captcha_kb(ch),
        )
        return

    missing = await check_force_subs(bot, uid)
    if missing and not is_admin(uid):
        await message.answer("📢 يرجى الاشتراك أولًا:", reply_markup=force_sub_kb(missing))
        return

    await send_menu(bot, message.chat.id, uid)


@router.callback_query(F.data.startswith("cap:"))
async def on_captcha(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.from_user or not callback.data:
        return
    uid = callback.from_user.id
    _, cid, idx_s = callback.data.split(":")
    if cid == "refresh":
        ch = create_challenge(uid)
        await callback.message.edit_text(f"🛡️ <b>تحدٍ جديد:</b>\n<b>{ch.question}</b>", reply_markup=captcha_kb(ch))
        await callback.answer()
        return
    if not idx_s.isdigit():
        await callback.answer("اختيار غير صالح.", show_alert=True)
        return

    ok, msg = verify_challenge(uid, cid, int(idx_s))
    if not ok:
        new_ch = create_challenge(uid)
        await callback.message.edit_text(f"❌ {msg}\n\n<b>{new_ch.question}</b>", reply_markup=captcha_kb(new_ch))
        await callback.answer(msg, show_alert=True)
        return

    await mark_captcha_passed(uid)
    await callback.answer("✅ تم التحقق بنجاح!")

    awarded, referrer_id, reward = await award_referral_if_eligible(uid)
    if awarded and referrer_id and reward > 0:
        try:
            await bot.send_message(referrer_id, f"🎁 إحالة ناجحة! حصلت على <b>{reward}</b> نقطة.")
        except Exception:
            pass

    try:
        await callback.message.delete()
    except Exception:
        pass

    missing = await check_force_subs(bot, uid)
    if missing and not is_admin(uid):
        await bot.send_message(callback.message.chat.id, "📢 يرجى الاشتراك أولًا:", reply_markup=force_sub_kb(missing))
        return
    await send_menu(bot, callback.message.chat.id, uid, "🎉 تم تفعيل حسابك في NOVA STORE!")


@router.callback_query(F.data == "check_fsub")
async def on_check_fsub(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.from_user:
        return
    missing = await check_force_subs(bot, callback.from_user.id)
    if missing and not is_admin(callback.from_user.id):
        await callback.answer("❌ لم تكمل الاشتراك بعد.", show_alert=True)
        await callback.message.edit_reply_markup(reply_markup=force_sub_kb(missing))
        return
    await callback.answer("✅ تم التحقق!")
    try:
        await callback.message.delete()
    except Exception:
        pass
    await send_menu(bot, callback.message.chat.id, callback.from_user.id)


# --- أقسام المتجر والشراء ---
async def _render_category(msg: Message, cat_id: int, edit: bool = False) -> None:
    cat = await get_category(cat_id)
    if not cat or not cat["is_active"]:
        await msg.answer("⚠️ القسم غير متاح.")
        return
    prods = await list_products_by_category(cat_id)
    if not prods:
        txt = f"📂 <b>{cat['name']}</b>\nلا توجد منتجات متاحة حاليًا."
        if edit:
            await msg.edit_text(txt)
        else:
            await msg.answer(txt)
        return
    kb = InlineKeyboardBuilder()
    for p in prods:
        badge = "⚡ فوري" if p["delivery_type"] == "auto" else "👤 يدوي"
        kb.row(InlineKeyboardButton(text=f"💎 {p['name']} - {p['price_points']}ن ({badge})", callback_data=f"prod:{p['id']}"))
    txt = f"📂 <b>{cat['name']}</b>\nاختر منتجًا:"
    if edit:
        await msg.edit_text(txt, reply_markup=kb.as_markup())
    else:
        await msg.answer(txt, reply_markup=kb.as_markup())


@router.message(F.text == "🛍️ المتجر")
async def msg_store(message: Message, bot: Bot) -> None:
    if not await guard_access(message, bot):
        return
    cats = await list_categories()
    if not cats:
        await message.answer("🛍️ لا توجد أقسام مضافة بعد.")
        return
    kb = InlineKeyboardBuilder()
    for c in cats:
        kb.row(InlineKeyboardButton(text=f"📂 {c['name']}", callback_data=f"cat:{c['id']}"))
    await message.answer("🛍️ <b>أقسام NOVA STORE</b>:", reply_markup=kb.as_markup())


@router.message(F.text.startswith("📂 "))
async def msg_cat_btn(message: Message, bot: Bot) -> None:
    if not await guard_access(message, bot):
        return
    name = message.text[3:].strip()
    matched = next((c for c in await list_categories() if c["name"] == name), None)
    if matched:
        await _render_category(message, int(matched["id"]), edit=False)


@router.callback_query(F.data.startswith("cat:"))
async def cb_cat(callback: CallbackQuery, bot: Bot) -> None:
    if not await guard_access(callback, bot):
        return
    cid = callback.data.split(":", 1)[1]
    if cid.isdigit():
        await _render_category(callback.message, int(cid), edit=True)
    await callback.answer()


@router.callback_query(F.data.startswith("prod:"))
async def cb_prod(callback: CallbackQuery, bot: Bot) -> None:
    if not await guard_access(callback, bot):
        return
    pid_s = callback.data.split(":", 1)[1]
    if not pid_s.isdigit():
        return
    p = await get_product(int(pid_s))
    if not p or not p["is_active"]:
        await callback.answer("المنتج غير متاح.", show_alert=True)
        return
    d_lbl = "⚡ تسليم تلقائي" if p["delivery_type"] == "auto" else "👤 تسليم يدوي"
    lim_lbl = "غير محدود" if int(p["max_sales"]) == 0 else f"{p['sales_count']}/{p['max_sales']}"
    stk_line = f"📦 المخزون: <b>{p['stock_count']}</b>\n" if p["delivery_type"] == "auto" else ""
    txt = (
        f"💎 <b>{p['name']}</b>\n"
        f"📂 القسم: {p['category_name']}\n"
        f"💰 السعر: <b>{p['price_points']}</b> نقطة\n"
        f"🚚 التسليم: {d_lbl}\n"
        f"{stk_line}"
        f"📊 المبيعات: {lim_lbl}\n\n"
        f"{p['description'] or ''}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=f"🛒 شراء ({p['price_points']} نقطة)", callback_data=f"buy:{p['id']}")]]
    )
    if p.get("photo_file_id"):
        await callback.message.delete()
        await bot.send_photo(callback.message.chat.id, p["photo_file_id"], caption=txt, reply_markup=kb)
    else:
        await callback.message.edit_text(txt, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("buy:"))
async def cb_buy(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.from_user or not await guard_access(callback, bot):
        return
    pid_s = callback.data.split(":", 1)[1]
    if not pid_s.isdigit():
        return
    uid = callback.from_user.id
    lock = _PURCHASE_LOCKS.setdefault(uid, asyncio.Lock())
    if lock.locked():
        await callback.answer("⏳ جارٍ تنفيذ طلبك...", show_alert=True)
        return

    async with lock:
        res = await execute_purchase(uid, int(pid_s))
        if not res.get("ok"):
            await callback.answer(res.get("error", "فشل الشراء."), show_alert=True)
            return

        await callback.answer("✅ تم الشراء!")
        now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if res["delivery_type"] == "auto":
            await bot.send_message(
                uid,
                f"🎉 <b>تم الشراء بنجاح!</b>\n"
                f"🧾 رقم الطلب: <code>{res['order_code']}</code>\n"
                f"📦 المنتج: <b>{res['product_name']}</b>\n"
                f"💳 رصيدك المتبقي: <b>{res['new_balance']}</b> نقطة\n\n"
                f"🔐 <b>بيانات التسليم:</b>\n<pre>{res['delivered_plain']}</pre>",
            )
        else:
            await bot.send_message(
                uid,
                f"✅ <b>تم تأكيد طلبك (تسليم يدوي)</b>\n"
                f"🧾 رقم الطلب: <code>{res['order_code']}</code>\n"
                f"📦 المنتج: <b>{res['product_name']}</b>\n"
                f"💳 رصيدك المتبقي: <b>{res['new_balance']}</b> نقطة\n"
                f"📞 حساب التواصل: <b>{res['manual_contact'] or 'الإدارة'}</b>",
            )

        for aid in ADMIN_IDS:
            try:
                await bot.send_message(
                    aid,
                    f"🛒 <b>طلب جديد ({res['delivery_type']})</b>\n"
                    f"🧾 الطلب: <code>{res['order_code']}</code>\n"
                    f"👤 المشتري: {callback.from_user.full_name} (@{callback.from_user.username or '—'}) | <code>{uid}</code>\n"
                    f"📦 المنتج: {res['product_name']} ({res['price_points']}ن)\n"
                    f"📅 التاريخ: {now_s}",
                )
            except Exception:
                pass


# --- حسابي، النقاط، الإحالة، المهام، الأكواد، مشترياتي، الدعم ---
@router.message(F.text == "👤 حسابي")
async def msg_account(message: Message, bot: Bot) -> None:
    if not message.from_user or not await guard_access(message, bot):
        return
    u = await get_user(message.from_user.id)
    rs = await get_referral_stats(message.from_user.id)
    await message.answer(
        f"👤 <b>حسابي</b>\n"
        f"🆔 <code>{u['user_id']}</code>\n"
        f"🙋 الاسم: {u['full_name']}\n"
        f"💰 النقاط: <b>{u['points']}</b>\n"
        f"👥 الإحالات: <b>{rs['ref_count']}</b> (مكافآت: <b>{rs['ref_points']}</b>ن)"
    )


@router.message(F.text == "💰 رصيدي من النقاط")
async def msg_points(message: Message, bot: Bot) -> None:
    if not message.from_user or not await guard_access(message, bot):
        return
    u = await get_user(message.from_user.id)
    await message.answer(f"💰 رصيدك الحالي: <b>{u['points']}</b> نقطة 💎")


@router.message(F.text == "🎁 الإحالة")
async def msg_ref(message: Message, bot: Bot) -> None:
    if not message.from_user or not await guard_access(message, bot):
        return
    me = await bot.get_me()
    uid = message.from_user.id
    rs = await get_referral_stats(uid)
    rew = await get_setting("referral_reward", "25")
    link = f"https://t.me/{me.username}?start=ref_{uid}"
    await message.answer(
        f"🎁 <b>نظام الإحالة</b>\n"
        f"💎 مكافأة الإحالة: <b>{rew}</b> نقطة\n"
        f"👥 إحالاتك: <b>{rs['ref_count']}</b> | نقاطك منها: <b>{rs['ref_points']}</b>\n"
        f"🔗 رابطك:\n<code>{link}</code>"
    )


@router.message(F.text == "📋 المهام")
async def msg_tasks(message: Message, bot: Bot) -> None:
    if not await guard_access(message, bot):
        return
    tasks = await list_tasks()
    if not tasks:
        await message.answer("📋 لا توجد مهام حاليًا.")
        return
    kb = InlineKeyboardBuilder()
    for t in tasks:
        kb.row(
            InlineKeyboardButton(text=f"📢 {t['title']}", url=t["invite_link"]),
            InlineKeyboardButton(text=f"✅ تحقق (+{t['reward_points']}ن)", callback_data=f"verify_t:{t['id']}"),
        )
    await message.answer("📋 <b>المهام المتاحة:</b>", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("verify_t:"))
async def cb_verify_t(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.from_user or not await guard_access(callback, bot):
        return
    tid_s = callback.data.split(":", 1)[1]
    if not tid_s.isdigit():
        return
    t = await get_task(int(tid_s))
    if not t or not t["is_active"]:
        await callback.answer("غير متاحة.", show_alert=True)
        return
    raw = str(t["chat_id"]).strip()
    target: int | str = int(raw) if raw.lstrip("-").isdigit() else raw
    try:
        m = await bot.get_chat_member(target, callback.from_user.id)
        if getattr(m, "status", "") in ("left", "kicked"):
            await callback.answer("⚠️ انضم أولًا ثم اضغط تحقق.", show_alert=True)
            return
    except Exception:
        await callback.answer("⚠️ تعذر التحقق من العضوية.", show_alert=True)
        return
    _, msg = await claim_task_reward(int(t["id"]), callback.from_user.id)
    await callback.answer(msg, show_alert=True)


@router.message(F.text == "🎟️ أكواد النقاط")
async def msg_coupon_prompt(message: Message, state: FSMContext, bot: Bot) -> None:
    if not await guard_access(message, bot):
        return
    await state.set_state(UserStates.waiting_coupon)
    await message.answer("🎟️ أرسل كود النقاط (مثال: <code>NOVA100</code>):")


@router.message(UserStates.waiting_coupon)
async def msg_coupon_apply(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.from_user or not message.text:
        return
    await state.clear()
    if not await guard_access(message, bot):
        return
    ok, msg = await redeem_coupon(message.from_user.id, message.text)
    await message.answer(("✅ " if ok else "❌ ") + msg)


@router.message(F.text == "🛒 مشترياتي")
async def msg_purchases(message: Message, bot: Bot) -> None:
    if not message.from_user or not await guard_access(message, bot):
        return
    orders = await get_user_orders(message.from_user.id)
    if not orders:
        await message.answer("🛒 لا توجد مشتريات بعد.")
        return
    lines = ["🛒 <b>مشترياتك:</b>\n"]
    for o in orders:
        lines.append(
            f"• <code>{o['order_code']}</code> | {o['product_name']} | {o['price_points']}ن\n"
            f"  التسليم: <code>{o.get('delivered_plain') or '—'}</code>"
        )
    await message.answer("\n".join(lines))


@router.message(F.text == "📞 الدعم والتواصل")
async def msg_support(message: Message, bot: Bot) -> None:
    if not await guard_access(message, bot):
        return
    sup = await get_setting("support_contact", "@NovaStoreSupport")
    await message.answer(f"📞 الدعم الفني: <b>{sup}</b>")


# ==============================================================================
# لوحة تحكم المالك
# ==============================================================================
@router.message(F.text == "🛡️ لوحة تحكم المالك")
async def adm_open(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        await message.answer("⛔ للمالك فقط.")
        return
    await state.clear()
    await message.answer("🛡️ <b>لوحة تحكم المالك — NOVA STORE</b>", reply_markup=admin_kb())


@router.callback_query(F.data == "adm:home")
async def adm_home(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    await state.clear()
    await callback.message.edit_text("🛡️ <b>لوحة تحكم المالك — NOVA STORE</b>", reply_markup=admin_kb())
    await callback.answer()


@router.callback_query(F.data == "adm:cats")
async def adm_cats(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    cats = await list_categories(True)
    txt = "\n".join([f"• #{c['id']}: {c['name']}" for c in cats]) or "لا توجد أقسام."
    await state.set_state(AdminStates.cat_action)
    await callback.message.edit_text(
        f"📂 <b>الأقسام:</b>\n{txt}\n\n"
        f"أرسل اسم قسم جديد، أو <code>rename:ID:الاسم</code>، أو <code>del:ID</code>",
        reply_markup=back_admin_kb(),
    )
    await callback.answer()


@router.message(AdminStates.cat_action)
async def adm_cat_exec(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id) or not message.text:
        return
    await state.clear()
    t = message.text.strip()
    if t.startswith("rename:"):
        p = t.split(":", 2)
        ok, m = await rename_category(int(p[1]), p[2]) if len(p) == 3 and p[1].isdigit() else (False, "صيغة خاطئة")
    elif t.startswith("del:"):
        p = t.split(":", 1)
        ok, m = await delete_category(int(p[1])) if len(p) == 2 and p[1].isdigit() else (False, "صيغة خاطئة")
    else:
        ok, m = await create_category(t)
    await message.answer(("✅ " if ok else "❌ ") + m, reply_markup=back_admin_kb())


@router.callback_query(F.data == "adm:prods")
async def adm_prods(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    cats = await list_categories(True)
    c_txt = "\n".join([f"#{c['id']}: {c['name']}" for c in cats]) or "أضف قسمًا أولًا"
    await state.set_state(AdminStates.prod_action)
    await callback.message.edit_text(
        f"🛍️ <b>المنتجات</b>\nالأقسام: {c_txt}\n\n"
        f"أرسل:\n<code>cat_id | الاسم | السعر | auto_or_manual | جهة_تواصل_أو_- | حد_المبيعات(0=غير_محدود) | الوصف</code>\n"
        f"أو لحذف: <code>delprod:ID</code>",
        reply_markup=back_admin_kb(),
    )
    await callback.answer()


@router.message(AdminStates.prod_action)
async def adm_prod_exec(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id) or not message.text:
        return
    await state.clear()
    t = message.text.strip()
    if t.startswith("delprod:") and t.split(":", 1)[1].strip().isdigit():
        ok, m = await delete_product(int(t.split(":", 1)[1].strip()))
        await message.answer(("✅ " if ok else "❌ ") + m, reply_markup=back_admin_kb())
        return
    parts = [x.strip() for x in t.split("|")]
    if len(parts) < 6 or not parts[0].isdigit() or not parts[2].isdigit() or not parts[5].isdigit():
        await message.answer("❌ صيغة غير صحيحة.", reply_markup=back_admin_kb())
        return
    photo_id = message.photo[-1].file_id if message.photo else None
    ok, m, pid = await create_product(
        int(parts[0]),
        parts[1],
        parts[6] if len(parts) > 6 else "",
        int(parts[2]),
        parts[3].lower(),
        None if parts[4] in ("", "-") else parts[4],
        photo_id,
        int(parts[5]),
    )
    await message.answer(("✅ " if ok else "❌ ") + f"{m} (ID: {pid})", reply_markup=back_admin_kb())


@router.callback_query(F.data == "adm:stock")
async def adm_stock(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.stock_action)
    await callback.message.edit_text(
        "📦 <b>إضافة مخزون تسليم تلقائي</b>\nالسطر الأول: <code>PRODUCT_ID</code>\nالأسطر التالية: عنصر في كل سطر.",
        reply_markup=back_admin_kb(),
    )
    await callback.answer()


@router.message(AdminStates.stock_action)
async def adm_stock_exec(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id) or not message.text:
        return
    await state.clear()
    lines = [x.strip() for x in message.text.strip().splitlines() if x.strip()]
    if len(lines) < 2 or not lines[0].isdigit():
        await message.answer("❌ صيغة غير صحيحة.", reply_markup=back_admin_kb())
        return
    ok, m = await add_inventory_items(int(lines[0]), lines[1:], message.from_user.id)
    await message.answer(("✅ " if ok else "❌ ") + m, reply_markup=back_admin_kb())


@router.callback_query(F.data == "adm:orders")
async def adm_orders(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    async with get_db() as db:
        rows = [dict(r) for r in await (await db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 10")).fetchall()]
    txt = "\n".join([f"• <code>{r['order_code']}</code> | {r['product_name']} | {r['price_points']}ن | مستخدم:{r['user_id']}" for r in rows]) or "لا توجد طلبات."
    await callback.message.edit_text(f"🧾 <b>آخر 10 طلبات:</b>\n{txt}", reply_markup=back_admin_kb())
    await callback.answer()


@router.callback_query(F.data == "adm:users")
async def adm_users(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    async with get_db() as db:
        rows = [dict(r) for r in await (await db.execute("SELECT user_id, full_name, points, is_banned FROM users ORDER BY last_active DESC LIMIT 10")).fetchall()]
    txt = "\n".join([f"• <code>{r['user_id']}</code> | {r['full_name']} | {r['points']}ن | {'🚫' if r['is_banned'] else '✅'}" for r in rows])
    await callback.message.edit_text(f"👥 <b>المستخدمون:</b>\n{txt}", reply_markup=back_admin_kb())
    await callback.answer()


@router.callback_query(F.data == "adm:points")
async def adm_points(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.points_action)
    await callback.message.edit_text("💰 أرسل: <code>USER_ID +100</code> أو <code>USER_ID -50</code>", reply_markup=back_admin_kb())
    await callback.answer()


@router.message(AdminStates.points_action)
async def adm_points_exec(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id) or not message.text:
        return
    await state.clear()
    p = message.text.strip().split()
    if len(p) != 2 or not p[0].isdigit():
        await message.answer("❌ صيغة غير صحيحة.", reply_markup=back_admin_kb())
        return
    try:
        delta = int(p[1])
    except ValueError:
        await message.answer("❌ رقم غير صحيح.", reply_markup=back_admin_kb())
        return
    ok, m, bal = await adjust_points(int(p[0]), delta, message.from_user.id, "admin_panel")
    await message.answer(("✅ " if ok else "❌ ") + f"{m} (الرصيد: {bal})", reply_markup=back_admin_kb())


@router.callback_query(F.data == "adm:coupons")
async def adm_coupons(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    async with get_db() as db:
        rows = [dict(r) for r in await (await db.execute("SELECT * FROM coupons ORDER BY id DESC LIMIT 10")).fetchall()]
    txt = "\n".join([f"• #{r['id']} <b>{r['code']}</b> +{r['reward_points']}ن ({r['used_count']}/{r['max_uses']}) {'مفعّل' if r['is_active'] else 'متوقف'}" for r in rows]) or "لا توجد أكواد."
    await state.set_state(AdminStates.coupon_action)
    await callback.message.edit_text(
        f"🎟️ <b>الأكواد:</b>\n{txt}\n\n"
        f"لإنشاء: <code>CODE POINTS MAX_USES [YYYY-MM-DD]</code>\n"
        f"لتبديل الحالة: <code>toggle:ID</code>",
        reply_markup=back_admin_kb(),
    )
    await callback.answer()


@router.message(AdminStates.coupon_action)
async def adm_coupon_exec(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id) or not message.text:
        return
    await state.clear()
    t = message.text.strip()
    if t.startswith("toggle:") and t.split(":", 1)[1].strip().isdigit():
        ok, m = await toggle_coupon(int(t.split(":", 1)[1].strip()))
        await message.answer(("✅ " if ok else "❌ ") + m, reply_markup=back_admin_kb())
        return
    p = t.split()
    if len(p) < 3 or not p[1].isdigit() or not p[2].isdigit():
        await message.answer("❌ صيغة غير صحيحة.", reply_markup=back_admin_kb())
        return
    exp = f"{p[3]} 23:59:59" if len(p) >= 4 else None
    ok, m = await create_coupon(p[0], int(p[1]), int(p[2]), exp)
    await message.answer(("✅ " if ok else "❌ ") + m, reply_markup=back_admin_kb())


@router.callback_query(F.data == "adm:refs")
async def adm_refs(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    cur = await get_setting("referral_reward", "25")
    await state.set_state(AdminStates.ref_reward)
    await callback.message.edit_text(f"🎁 مكافأة الإحالة الحالية: <b>{cur}</b> نقطة.\nأرسل الرقم الجديد:", reply_markup=back_admin_kb())
    await callback.answer()


@router.message(AdminStates.ref_reward)
async def adm_refs_exec(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id) or not message.text or not message.text.strip().isdigit():
        return
    await state.clear()
    await set_setting("referral_reward", message.text.strip())
    await message.answer("✅ تم التحديث.", reply_markup=back_admin_kb())


@router.callback_query(F.data == "adm:tasks")
async def adm_tasks(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    tasks = await list_tasks(True)
    txt = "\n".join([f"• #{t['id']} {t['title']} (+{t['reward_points']}ن)" for t in tasks]) or "لا توجد مهام."
    await state.set_state(AdminStates.task_action)
    await callback.message.edit_text(
        f"📋 <b>المهام:</b>\n{txt}\n\nإضافة: <code>العنوان | CHAT_ID | https://t.me/link | النقاط</code>\nحذف: <code>deltask:ID</code>",
        reply_markup=back_admin_kb(),
    )
    await callback.answer()


@router.message(AdminStates.task_action)
async def adm_tasks_exec(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id) or not message.text:
        return
    await state.clear()
    t = message.text.strip()
    if t.startswith("deltask:") and t.split(":", 1)[1].strip().isdigit():
        ok, m = await delete_task(int(t.split(":", 1)[1].strip()))
        await message.answer(("✅ " if ok else "❌ ") + m, reply_markup=back_admin_kb())
        return
    p = [x.strip() for x in t.split("|")]
    if len(p) != 4 or not p[3].isdigit():
        await message.answer("❌ صيغة غير صحيحة.", reply_markup=back_admin_kb())
        return
    ok, m = await create_task(p[0], p[1], p[2], int(p[3]))
    await message.answer(("✅ " if ok else "❌ ") + m, reply_markup=back_admin_kb())


@router.callback_query(F.data == "adm:fsub")
async def adm_fsub(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    subs = await list_force_sub(True)
    txt = "\n".join([f"• #{s['id']} {s['title']} ({s['chat_id']})" for s in subs]) or "فارغ."
    await state.set_state(AdminStates.fsub_action)
    await callback.message.edit_text(
        f"📢 <b>الاشتراك الإجباري:</b>\n{txt}\n\nإضافة: <code>الاسم | CHAT_ID | https://t.me/link</code>\nحذف: <code>delfsub:ID</code>",
        reply_markup=back_admin_kb(),
    )
    await callback.answer()


@router.message(AdminStates.fsub_action)
async def adm_fsub_exec(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id) or not message.text:
        return
    await state.clear()
    t = message.text.strip()
    if t.startswith("delfsub:") and t.split(":", 1)[1].strip().isdigit():
        ok, m = await delete_force_sub(int(t.split(":", 1)[1].strip()))
        await message.answer(("✅ " if ok else "❌ ") + m, reply_markup=back_admin_kb())
        return
    p = [x.strip() for x in t.split("|")]
    if len(p) != 3:
        await message.answer("❌ صيغة غير صحيحة.", reply_markup=back_admin_kb())
        return
    ok, m = await add_force_sub(p[0], p[1], p[2])
    await message.answer(("✅ " if ok else "❌ ") + m, reply_markup=back_admin_kb())


@router.callback_query(F.data == "adm:stats")
async def adm_stats(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    s = await get_stats()
    top = "\n".join([f"  - {x['product_name']}: {x['cnt']} طلب" for x in s["top_products"]]) or "  - لا يوجد"
    await callback.message.edit_text(
        f"📊 <b>إحصائيات NOVA STORE</b>\n"
        f"👥 المستخدمون: <b>{s['total_users']}</b> (جدد: {s['new_users']} | نشطون: {s['active_users']})\n"
        f"💰 النقاط المتداولة: <b>{s['total_points']}</b>\n"
        f"🛒 إجمالي المشتريات: <b>{s['total_spent']}</b> نقطة ({s['orders_cnt']} طلب)\n"
        f"📦 المنتجات المتوفرة: <b>{s['avail_prods']}</b>\n"
        f"🎁 الإحالات: <b>{s['ref_cnt']}</b>\n"
        f"📋 نقاط المهام: <b>{s['task_pts']}</b> | نقاط الأكواد: <b>{s['coupon_pts']}</b>\n"
        f"🏆 الأكثر مبيعًا:\n{top}",
        reply_markup=back_admin_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "adm:bcast")
async def adm_bcast(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.broadcast_msg)
    await callback.message.edit_text("📣 أرسل نص الإشعار الجماعي:", reply_markup=back_admin_kb())
    await callback.answer()


@router.message(AdminStates.broadcast_msg)
async def adm_bcast_exec(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.from_user or not is_admin(message.from_user.id) or not message.text:
        return
    await state.clear()
    async with get_db() as db:
        uids = [int(r["user_id"]) for r in await (await db.execute("SELECT user_id FROM users WHERE is_banned = 0")).fetchall()]
    sent = 0
    for uid in uids:
        try:
            await bot.send_message(uid, f"📣 <b>إشعار NOVA STORE</b>\n\n{message.text}")
            sent += 1
        except Exception:
            pass
        await asyncio.sleep(0.03)
    await message.answer(f"✅ تم الإرسال إلى {sent}/{len(uids)}.", reply_markup=back_admin_kb())


@router.callback_query(F.data == "adm:ban")
async def adm_ban(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.ban_action)
    await callback.message.edit_text("🚫 أرسل: <code>ban:USER_ID</code> أو <code>unban:USER_ID</code>", reply_markup=back_admin_kb())
    await callback.answer()


@router.message(AdminStates.ban_action)
async def adm_ban_exec(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id) or not message.text:
        return
    await state.clear()
    p = message.text.strip().split(":", 1)
    if len(p) != 2 or not p[1].isdigit() or p[0] not in ("ban", "unban"):
        await message.answer("❌ صيغة خاطئة.", reply_markup=back_admin_kb())
        return
    ok = await set_ban_status(int(p[1]), p[0] == "ban", message.from_user.id)
    await message.answer("✅ تم." if ok else "❌ غير موجود.", reply_markup=back_admin_kb())


@router.callback_query(F.data == "adm:maint")
async def adm_maint(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    nv = "0" if await get_setting("maintenance_mode", "0") == "1" else "1"
    await set_setting("maintenance_mode", nv)
    await callback.message.edit_text(f"🛠️ وضع الصيانة: <b>{'مفعّل' if nv == '1' else 'متوقف'}</b>", reply_markup=back_admin_kb())
    await callback.answer()


@router.callback_query(F.data == "adm:welcome")
async def adm_welcome(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.welcome_msg)
    await callback.message.edit_text("⚙️ أرسل رسالة الترحيب الجديدة:", reply_markup=back_admin_kb())
    await callback.answer()


@router.message(AdminStates.welcome_msg)
async def adm_welcome_exec(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id) or not message.text:
        return
    await state.clear()
    await set_setting("welcome_message", message.text.strip())
    await message.answer("✅ تم التحديث.", reply_markup=back_admin_kb())


@router.callback_query(F.data == "adm:logs")
async def adm_logs(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        return
    bpath = await create_backup()
    async with get_db() as db:
        logs = [dict(r) for r in await (await db.execute("SELECT action, details, created_at FROM audit_logs ORDER BY id DESC LIMIT 8")).fetchall()]
    l_txt = "\n".join([f"• [{x['created_at']}] {x['action']} ({x['details']})" for x in logs]) or "لا توجد سجلات."
    await callback.message.edit_text(f"🗄️ نسخة احتياطية: <code>{bpath}</code>\n\n📜 <b>السجل:</b>\n{l_txt}", reply_markup=back_admin_kb())
    await callback.answer()


# ==============================================================================
# تشغيل البوت
# ==============================================================================
async def main() -> None:
    await init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    logger.info("NOVA STORE single-file bot running...")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
