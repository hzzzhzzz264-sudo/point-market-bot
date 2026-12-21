import asyncio
import json
import logging
import os
import random
import re
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
)
from aiogram.utils.deep_linking import create_start_link

# ================= الإعدادات الأساسية =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9241681663:AAGewOZ0iVaZ78eAawyWlLYCMM7UHP7WWnA")
OWNER_ID = int(os.getenv("OWNER_ID", "8704088385"))
DB_PATH = os.getenv("DB_PATH", "data/point_market.db")
DEFAULT_REFERRAL_REWARD = 1
DEFAULT_LISTING_FEE = 2
DEFAULT_PROMO_COST_PER_MEMBER = 1
DEFAULT_PROMO_REWARD_PER_JOIN = 1
PROMO_LEAVE_PENALTY_DAYS = 10
PROMO_LEAVE_PENALTY_POINTS = 3
DEFAULT_SUPPORT_CONTACT = "@NIRKAGE"
DEFAULT_POINTS_SELLER_USERNAME = "@NIRKAGE"

WELCOME_TRUST_TEXT = (
    "✨ <b>أهلاً بك في وجهتك الموثوقة للنقاط والمنتجات الرقمية!</b>\n"
    "تجربة سريعة، تسليم مضمون، وشفافية كاملة في كل خطوة.\n"
    "👇 اختر وجهتك من القائمة أدناه:"
)

FRUIT_POOL: list[tuple[str, str, str]] = [
    ("apple", "🍎", "التفاحة"),
    ("banana", "🍌", "الموزة"),
    ("grapes", "🍇", "العنب"),
    ("strawberry", "🍓", "الفراولة"),
    ("watermelon", "🍉", "البطيخ"),
    ("peach", "🍑", "الخوخ"),
    ("pineapple", "🍍", "الأناناس"),
    ("cherry", "🍒", "الكرز"),
]

SELLER_PAYMENT_OPTIONS: list[tuple[str, str]] = [
    ("💵 دولار ($)", "دولار ($)"),
    ("🇩🇿 دينار جزائري (دج)", "دينار جزائري (دج)"),
    ("📱 فليكسي", "فليكسي"),
    ("💳 باي بال (PayPal)", "باي بال (PayPal)"),
    ("🟡 بينانس (Binance)", "بينانس (Binance)"),
    ("⭐ نجوم تيليجرام", "نجوم تيليجرام"),
]

GEMS_PAYMENT_METHODS: dict[str, str] = {
    "binance": "🟡 بينانس (Binance)",
    "paypal": "💳 باي بال (PayPal)",
    "stars": "⭐ نجوم تيليجرام (Telegram Stars)",
}

DEFAULT_GEMS_PACKAGES: dict[str, list[dict[str, Any]]] = {
    "binance": [
        {"gems": 50, "price": "1 USDT"},
        {"gems": 120, "price": "2 USDT"},
        {"gems": 350, "price": "5 USDT"},
    ],
    "paypal": [
        {"gems": 50, "price": "1.5$"},
        {"gems": 120, "price": "3$"},
        {"gems": 350, "price": "6$"},
    ],
    "stars": [
        {"gems": 50, "price": "50 نجمة ⭐"},
        {"gems": 120, "price": "100 نجمة ⭐"},
        {"gems": 350, "price": "250 نجمة ⭐"},
    ],
}

CAPTCHA_COOLDOWNS: dict[int, float] = {}
CAPTCHA_FAILS: dict[int, int] = {}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("point_market")


def _btn(
    text: str,
    *,
    callback_data: Optional[str] = None,
    url: Optional[str] = None,
    style: Optional[str] = None,
) -> InlineKeyboardButton:
    kwargs: dict[str, Any] = {"text": text}
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if url is not None:
        kwargs["url"] = url
    if style is not None:
        kwargs["style"] = style
    try:
        return InlineKeyboardButton(**kwargs)
    except TypeError:
        kwargs.pop("style", None)
        return InlineKeyboardButton(**kwargs)


def utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def parse_utc_str(dt_str: str) -> Optional[datetime]:
    try:
        return datetime.strptime(dt_str.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def is_within_penalty_window(claimed_at_str: str) -> bool:
    claimed_dt = parse_utc_str(claimed_at_str)
    if not claimed_dt:
        return True
    now_dt = datetime.now(timezone.utc)
    return (now_dt - claimed_dt) < timedelta(days=PROMO_LEAVE_PENALTY_DAYS)


def format_currency_label(currency: Optional[str]) -> str:
    return "جوهرة 💎" if (currency or "points") == "gems" else "نقطة"


def format_price_display(price: int, currency: Optional[str]) -> str:
    cur = currency or "points"
    return f"{price} 💎" if cur == "gems" else f"{price} نقطة"


def serialize_delivery_message(message: Message) -> Optional[str]:
    caption = (message.caption or "").strip("\r\n")
    if message.document:
        return json.dumps(
            {
                "kind": "document",
                "file_id": message.document.file_id,
                "caption": caption,
                "file_name": message.document.file_name or "file",
            },
            ensure_ascii=False,
        )
    if message.video:
        return json.dumps(
            {
                "kind": "video",
                "file_id": message.video.file_id,
                "caption": caption,
            },
            ensure_ascii=False,
        )
    if message.photo:
        return json.dumps(
            {
                "kind": "photo",
                "file_id": message.photo[-1].file_id,
                "caption": caption,
            },
            ensure_ascii=False,
        )
    if message.audio:
        return json.dumps(
            {
                "kind": "audio",
                "file_id": message.audio.file_id,
                "caption": caption,
            },
            ensure_ascii=False,
        )
    if message.voice:
        return json.dumps(
            {
                "kind": "voice",
                "file_id": message.voice.file_id,
                "caption": caption,
            },
            ensure_ascii=False,
        )
    if message.animation:
        return json.dumps(
            {
                "kind": "animation",
                "file_id": message.animation.file_id,
                "caption": caption,
            },
            ensure_ascii=False,
        )
    if message.text and message.text.strip():
        return message.text.strip("\r\n")
    return None


def parse_delivery_payload(raw_text: str) -> list[str]:
    text = raw_text.strip("\r\n")
    if not text.strip():
        return []
    if text.startswith("{") and '"kind"' in text:
        return [text]
    if "\n---\n" in text:
        return [chunk.strip("\r\n") for chunk in text.split("\n---\n") if chunk.strip()]
    return [text]


def _extract_media_items(raw_content: str) -> tuple[list[dict[str, Any]], list[str]]:
    media_items: list[dict[str, Any]] = []
    text_parts: list[str] = []
    for block in (raw_content or "").split("\n\n"):
        cleaned = block.strip()
        if not cleaned:
            continue
        if cleaned.startswith("{") and '"kind"' in cleaned:
            try:
                obj = json.loads(cleaned)
                if isinstance(obj, dict) and obj.get("kind") and obj.get("file_id"):
                    media_items.append(obj)
                    continue
            except Exception:
                pass
        text_parts.append(cleaned)
    return media_items, text_parts


async def send_delivery_to_chat(
    bot: Bot,
    chat_id: int,
    header_html: str,
    raw_content: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    media_items, text_parts = _extract_media_items(raw_content)

    if not media_items:
        joined_text = "\n\n".join(text_parts)
        full_msg = f"{header_html}\n\n🎁 <b>محتوى التسليم:</b>\n<pre>{joined_text}</pre>"
        await bot.send_message(chat_id=chat_id, text=full_msg, reply_markup=reply_markup)
        return

    extra_txt = f"\n\n📝 <b>بيانات إضافية:</b>\n<pre>{chr(10).join(text_parts)}</pre>" if text_parts else ""
    await bot.send_message(
        chat_id=chat_id,
        text=f"{header_html}{extra_txt}\n\n🎁 <b>محتوى التسليم مرفق أدناه:</b>",
        reply_markup=reply_markup,
    )

    for item in media_items:
        kind = str(item.get("kind"))
        file_id = str(item.get("file_id"))
        cap = str(item.get("caption") or "").strip() or None
        try:
            if kind == "document":
                await bot.send_document(chat_id=chat_id, document=file_id, caption=cap)
            elif kind == "video":
                await bot.send_video(chat_id=chat_id, video=file_id, caption=cap)
            elif kind == "photo":
                await bot.send_photo(chat_id=chat_id, photo=file_id, caption=cap)
            elif kind == "audio":
                await bot.send_audio(chat_id=chat_id, audio=file_id, caption=cap)
            elif kind == "voice":
                await bot.send_voice(chat_id=chat_id, voice=file_id, caption=cap)
            elif kind == "animation":
                await bot.send_animation(chat_id=chat_id, animation=file_id, caption=cap)
        except Exception as exc:
            logger.warning("Failed sending delivery media (%s) to %s: %s", kind, chat_id, exc)


def format_delivery_preview_for_orders(raw_content: str) -> str:
    media_items, text_parts = _extract_media_items(raw_content)
    lines: list[str] = []
    if text_parts:
        lines.append(f"<pre>{chr(10).join(text_parts)}</pre>")
    kind_labels = {
        "document": "📁 ملف مرفق",
        "video": "🎬 فيديو مرفق",
        "photo": "🖼️ صورة مرفقة",
        "audio": "🎵 ملف صوتي",
        "voice": "🎙️ رسالة صوتية",
        "animation": "🎞️ صورة متحركة",
    }
    for m in media_items:
        lbl = kind_labels.get(str(m.get("kind")), "📎 مرفق")
        fn = f" ({m['file_name']})" if m.get("file_name") else ""
        cap = f" — {m['caption']}" if m.get("caption") else ""
        lines.append(f"• {lbl}{fn}{cap}")
    return "\n".join(lines) if lines else "<i>تم التسليم</i>"


async def send_product_media_message(
    bot: Bot,
    chat_id: int,
    prod: dict[str, Any],
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    media_id = str(prod.get("photo_file_id") or "").strip()
    media_type = str(prod.get("media_type") or "photo").strip()
    if media_id:
        if media_type == "video":
            await bot.send_video(chat_id=chat_id, video=media_id, caption=caption, reply_markup=reply_markup)
        else:
            await bot.send_photo(chat_id=chat_id, photo=media_id, caption=caption, reply_markup=reply_markup)
    else:
        await bot.send_message(chat_id=chat_id, text=caption, reply_markup=reply_markup)


def normalize_telegram_username(raw_val: Optional[str]) -> Optional[str]:
    if not raw_val:
        return None
    cleaned = raw_val.strip()
    if cleaned.startswith("https://t.me/"):
        cleaned = cleaned.split("https://t.me/", 1)[1].split("/")[0].split("?")[0]
    elif cleaned.startswith("http://t.me/"):
        cleaned = cleaned.split("http://t.me/", 1)[1].split("/")[0].split("?")[0]
    cleaned = cleaned.lstrip("@").strip()
    if not cleaned or not re.fullmatch(r"[A-Za-z0-9_]{3,32}", cleaned):
        return None
    return cleaned


def format_username_display(username: Optional[str], missing_label: str = "غير متوفر") -> str:
    clean = normalize_telegram_username(username)
    if clean:
        return f"@{clean}"
    return missing_label


def format_seller_handle(username: Optional[str], user_id: int) -> str:
    clean = normalize_telegram_username(username)
    if clean:
        return f"@{clean}"
    return f"<code>{user_id}</code>"


def build_seller_contact_url(username: Optional[str], user_id: int) -> str:
    clean = normalize_telegram_username(username)
    if clean:
        return f"https://t.me/{clean}"
    return f"tg://user?id={user_id}"


def parse_channel_target(raw_input: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    text = (raw_input or "").strip()
    if not text:
        return None, None, None

    if re.fullmatch(r"-?\d+", text):
        chat_id_str = text if text.startswith("-") else f"-100{text}"
        return chat_id_str, None, chat_id_str

    if text.startswith("@"):
        uname = text.lstrip("@").split("/")[0].split("?")[0].strip()
        if not uname:
            return None, None, None
        return f"@{uname}", f"https://t.me/{uname}", f"@{uname}"

    m_invite = re.search(r"(?:https?://)?(?:t\.me|telegram\.me)/\+([A-Za-z0-9_-]+)", text)
    if m_invite:
        url = f"https://t.me/+{m_invite.group(1)}"
        return None, url, url

    m_joinchat = re.search(r"(?:https?://)?(?:t\.me|telegram\.me)/joinchat/([A-Za-z0-9_-]+)", text)
    if m_joinchat:
        url = f"https://t.me/joinchat/{m_joinchat.group(1)}"
        return None, url, url

    m_pub = re.search(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]+)", text)
    if m_pub:
        uname = m_pub.group(1)
        if uname.lower() not in {"s", "c"}:
            return f"@{uname}", f"https://t.me/{uname}", f"@{uname}"

    return None, None, None


def format_quantity_label(prod: dict[str, Any]) -> str:
    if int(prod.get("is_unlimited_qty") or 0) == 1:
        return "لانهائي (∞)"
    qty = max(0, int(prod.get("stock_qty") or 0))
    return f"{qty}"


def user_screen_kb(uid: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            _btn("🛍️ المتجر", callback_data="u_secs", style="primary"),
            _btn("🛒 سوق الأعضاء", callback_data="u_mmkt:0", style="success"),
        ],
        [
            _btn("📢 عرض شيء للبيع", callback_data="u_sell_start", style="success"),
            _btn("💎 شراء جواهر", callback_data="u_buy_gems", style="primary"),
        ],
        [
            _btn("💰 محفظتي", callback_data="u_wallet", style="success"),
            _btn("🎁 جمع النقاط", callback_data="u_earn", style="primary"),
        ],
        [
            _btn("🔄 تبديل نقاط/جواهر", callback_data="u_swap", style="primary"),
            _btn("🎡 عجلة الحظ", callback_data="u_wheel", style="success"),
        ],
        [
            _btn("📣 تمويل قناة", callback_data="u_promo_add", style="primary"),
            _btn("📺 قنوات التمويل", callback_data="u_promo_list:0", style="success"),
        ],
        [
            _btn("👥 دعوة الأصدقاء", callback_data="u_ref", style="success"),
            _btn("📦 طلباتي ومشترياتي", callback_data="u_orders", style="primary"),
        ],
        [
            _btn("⭐ تقييم البوت", callback_data="u_review", style="primary"),
            _btn("📊 إحصائياتي", callback_data="u_stats", style="success"),
        ],
        [
            _btn("📞 الدعم الفني", callback_data="u_support", style="primary"),
        ],
    ]
    if uid == OWNER_ID:
        rows.append([_btn("⚙️ لوحة تحكم المالك", callback_data="a_back", style="primary")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def user_cancel_home_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[_btn("🏠 إلغاء والعودة للقائمة الرئيسية", callback_data="u_home", style="danger")]]
    )


def user_skip_or_cancel_kb(skip_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("⏭️ تخطي", callback_data=skip_cb, style="primary")],
            [_btn("🏠 إلغاء والعودة للقائمة الرئيسية", callback_data="u_home", style="danger")],
        ]
    )


def seller_payment_methods_kb() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(0, len(SELLER_PAYMENT_OPTIONS), 2):
        pair = [
            _btn(
                label,
                callback_data=f"u_sell_pm:{i}",
                style="primary" if i % 2 == 0 else "success",
            )
            for i, (label, _) in enumerate(SELLER_PAYMENT_OPTIONS[idx : idx + 2], start=idx)
        ]
        rows.append(pair)
    rows.append([_btn("✍️ كتابة طريقة بيع مخصصة", callback_data="u_sell_pm_custom", style="primary")])
    rows.append([_btn("🏠 إلغاء والعودة للقائمة الرئيسية", callback_data="u_home", style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_earn_points_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("📺 قنوات التمويل (+نقاط)", callback_data="u_promo_list:0", style="primary")],
            [_btn("🎟️ استخدام كود نقاط", callback_data="u_redeem_promo", style="success")],
            [_btn("💎 شراء جواهر مباشرة", callback_data="u_buy_gems", style="primary")],
            [_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="primary")],
        ]
    )


def admin_home_btn() -> InlineKeyboardButton:
    return _btn("🏠 القائمة الرئيسية", callback_data="a_back", style="success")


def admin_cancel_home_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[_btn("🏠 إلغاء والعودة للقائمة الرئيسية", callback_data="a_back", style="danger")]]
    )


def admin_skip_or_cancel_kb(skip_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("⏭️ تخطي", callback_data=skip_cb, style="primary")],
            [_btn("🏠 إلغاء والعودة للقائمة الرئيسية", callback_data="a_back", style="danger")],
        ]
    )


def admin_auto_code_or_cancel_kb(auto_cb: str = "a_prm_auto") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("🎲 تلقائي", callback_data=auto_cb, style="success")],
            [_btn("🏠 إلغاء والعودة للقائمة الرئيسية", callback_data="a_back", style="danger")],
        ]
    )


# ================= طبقة قاعدة البيانات (SQLite) =================
class Database:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = asyncio.Lock()

    def _connect_sync(self) -> sqlite3.Connection:
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    @staticmethod
    def _apply_points_delta_sync(
        conn: sqlite3.Connection,
        user_id: int,
        delta: int,
        tx_type: str,
        reason: str,
        now: str,
        related_order_id: Optional[int] = None,
    ) -> int:
        row = conn.execute("SELECT balance, earned_points, spent_points FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if not row:
            raise ValueError(f"User {user_id} not found")

        old_bal = int(row["balance"])
        new_bal = old_bal + delta

        if delta > 0:
            if old_bal < 0:
                recovered = min(delta, abs(old_bal))
                conn.execute(
                    """
                    UPDATE users
                    SET balance = ?,
                        earned_points = earned_points + ?,
                        spent_points = MAX(0, spent_points - ?)
                    WHERE user_id = ?
                    """,
                    (new_bal, delta, recovered, user_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE users
                    SET balance = ?,
                        earned_points = earned_points + ?
                    WHERE user_id = ?
                    """,
                    (new_bal, delta, user_id),
                )
        else:
            conn.execute(
                """
                UPDATE users
                SET balance = ?,
                    spent_points = spent_points + ?
                WHERE user_id = ?
                """,
                (new_bal, abs(delta), user_id),
            )

        conn.execute(
            """
            INSERT INTO transactions (user_id, tx_type, amount, balance_after, reason, related_order_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, tx_type, delta, new_bal, reason, related_order_id, now),
        )
        return new_bal

    @staticmethod
    def _apply_gems_delta_sync(
        conn: sqlite3.Connection,
        user_id: int,
        delta: int,
    ) -> int:
        row = conn.execute("SELECT gems_balance, earned_gems, spent_gems FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if not row:
            raise ValueError(f"User {user_id} not found")
        new_gems = int(row["gems_balance"]) + delta
        if delta > 0:
            conn.execute(
                "UPDATE users SET gems_balance = ?, earned_gems = earned_gems + ? WHERE user_id = ?",
                (new_gems, delta, user_id),
            )
        else:
            conn.execute(
                "UPDATE users SET gems_balance = ?, spent_gems = spent_gems + ? WHERE user_id = ?",
                (new_gems, abs(delta), user_id),
            )
        return new_gems

    async def init_db(self) -> None:
        async with self._lock:
            def _run() -> None:
                with self._connect_sync() as conn:
                    conn.executescript(
                        """
                        CREATE TABLE IF NOT EXISTS users (
                            user_id INTEGER PRIMARY KEY,
                            username TEXT,
                            full_name TEXT NOT NULL,
                            balance INTEGER NOT NULL DEFAULT 0,
                            earned_points INTEGER NOT NULL DEFAULT 0,
                            spent_points INTEGER NOT NULL DEFAULT 0,
                            referrer_id INTEGER,
                            referral_rewarded INTEGER NOT NULL DEFAULT 0,
                            is_verified INTEGER NOT NULL DEFAULT 0,
                            is_banned INTEGER NOT NULL DEFAULT 0,
                            created_at TEXT NOT NULL,
                            FOREIGN KEY (referrer_id) REFERENCES users(user_id) ON DELETE SET NULL
                        );

                        CREATE TABLE IF NOT EXISTS sections (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            name TEXT NOT NULL UNIQUE,
                            is_active INTEGER NOT NULL DEFAULT 1,
                            sort_order INTEGER NOT NULL DEFAULT 0,
                            created_at TEXT NOT NULL
                        );

                        CREATE TABLE IF NOT EXISTS products (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            section_id INTEGER NOT NULL,
                            seller_id INTEGER,
                            seller_username TEXT,
                            seller_name TEXT,
                            payment_method TEXT,
                            custom_price_text TEXT,
                            name TEXT NOT NULL,
                            description TEXT NOT NULL,
                            photo_file_id TEXT,
                            media_type TEXT NOT NULL DEFAULT 'photo',
                            price_points INTEGER NOT NULL CHECK (price_points >= 0),
                            currency TEXT NOT NULL DEFAULT 'points',
                            stock_qty INTEGER NOT NULL DEFAULT 1,
                            is_unlimited_qty INTEGER NOT NULL DEFAULT 0,
                            delivery_type TEXT NOT NULL CHECK (delivery_type IN ('auto', 'manual')),
                            delivery_handler_username TEXT,
                            visibility TEXT NOT NULL CHECK (visibility IN ('public', 'hidden_details', 'completely_hidden')),
                            special_code TEXT UNIQUE,
                            is_active INTEGER NOT NULL DEFAULT 1,
                            created_at TEXT NOT NULL,
                            FOREIGN KEY (section_id) REFERENCES sections(id) ON DELETE CASCADE,
                            FOREIGN KEY (seller_id) REFERENCES users(user_id) ON DELETE SET NULL
                        );

                        CREATE TABLE IF NOT EXISTS member_listings (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            seller_id INTEGER NOT NULL,
                            seller_username TEXT,
                            seller_name TEXT NOT NULL,
                            name TEXT NOT NULL,
                            description TEXT NOT NULL,
                            photo_file_id TEXT,
                            media_type TEXT NOT NULL DEFAULT 'photo',
                            payment_method TEXT NOT NULL,
                            custom_price_text TEXT NOT NULL,
                            is_active INTEGER NOT NULL DEFAULT 1,
                            created_at TEXT NOT NULL,
                            FOREIGN KEY (seller_id) REFERENCES users(user_id) ON DELETE CASCADE
                        );

                        CREATE TABLE IF NOT EXISTS inventory (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            product_id INTEGER NOT NULL,
                            delivery_data TEXT NOT NULL,
                            is_sold INTEGER NOT NULL DEFAULT 0,
                            sold_to_user_id INTEGER,
                            sold_at TEXT,
                            created_at TEXT NOT NULL,
                            FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
                            FOREIGN KEY (sold_to_user_id) REFERENCES users(user_id) ON DELETE SET NULL
                        );

                        CREATE TABLE IF NOT EXISTS orders (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            order_uid TEXT NOT NULL UNIQUE,
                            user_id INTEGER NOT NULL,
                            product_id INTEGER,
                            product_name TEXT NOT NULL,
                            price_points INTEGER NOT NULL CHECK (price_points >= 0),
                            currency TEXT NOT NULL DEFAULT 'points',
                            delivery_type TEXT NOT NULL CHECK (delivery_type IN ('auto', 'manual')),
                            delivery_handler_username TEXT,
                            delivery_content TEXT,
                            status TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'rejected')),
                            admin_note TEXT,
                            created_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL,
                            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE,
                            FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE SET NULL
                        );

                        CREATE TABLE IF NOT EXISTS transactions (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            user_id INTEGER NOT NULL,
                            tx_type TEXT NOT NULL,
                            amount INTEGER NOT NULL,
                            balance_after INTEGER NOT NULL,
                            reason TEXT NOT NULL,
                            related_order_id INTEGER,
                            created_at TEXT NOT NULL,
                            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE,
                            FOREIGN KEY (related_order_id) REFERENCES orders(id) ON DELETE SET NULL
                        );

                        CREATE TABLE IF NOT EXISTS referrals (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            referrer_id INTEGER NOT NULL,
                            referred_id INTEGER NOT NULL UNIQUE,
                            reward_points INTEGER NOT NULL DEFAULT 0,
                            status TEXT NOT NULL CHECK (status IN ('rewarded', 'rejected')),
                            created_at TEXT NOT NULL,
                            FOREIGN KEY (referrer_id) REFERENCES users(user_id) ON DELETE CASCADE,
                            FOREIGN KEY (referred_id) REFERENCES users(user_id) ON DELETE CASCADE
                        );

                        CREATE TABLE IF NOT EXISTS promo_codes (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            code TEXT NOT NULL UNIQUE,
                            points INTEGER NOT NULL CHECK (points > 0),
                            max_uses INTEGER NOT NULL CHECK (max_uses > 0),
                            used_count INTEGER NOT NULL DEFAULT 0 CHECK (used_count >= 0),
                            is_active INTEGER NOT NULL DEFAULT 1,
                            created_at TEXT NOT NULL
                        );

                        CREATE TABLE IF NOT EXISTS promo_code_uses (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            promo_id INTEGER NOT NULL,
                            user_id INTEGER NOT NULL,
                            used_at TEXT NOT NULL,
                            UNIQUE(promo_id, user_id),
                            FOREIGN KEY (promo_id) REFERENCES promo_codes(id) ON DELETE CASCADE,
                            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                        );

                        CREATE TABLE IF NOT EXISTS forced_channels (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            title TEXT NOT NULL,
                            chat_target TEXT NOT NULL,
                            join_url TEXT NOT NULL,
                            is_active INTEGER NOT NULL DEFAULT 1,
                            created_at TEXT NOT NULL
                        );

                        CREATE TABLE IF NOT EXISTS channel_promotions (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            owner_user_id INTEGER NOT NULL,
                            chat_id INTEGER NOT NULL,
                            title TEXT NOT NULL,
                            join_url TEXT NOT NULL,
                            target_members INTEGER NOT NULL CHECK (target_members > 0),
                            completed_members INTEGER NOT NULL DEFAULT 0 CHECK (completed_members >= 0),
                            cost_per_member INTEGER NOT NULL CHECK (cost_per_member > 0),
                            reward_per_join INTEGER NOT NULL CHECK (reward_per_join > 0),
                            is_active INTEGER NOT NULL DEFAULT 1,
                            created_at TEXT NOT NULL,
                            FOREIGN KEY (owner_user_id) REFERENCES users(user_id) ON DELETE CASCADE
                        );

                        CREATE TABLE IF NOT EXISTS channel_promotion_claims (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            promo_id INTEGER NOT NULL,
                            user_id INTEGER NOT NULL,
                            reward_points INTEGER NOT NULL,
                            is_left INTEGER NOT NULL DEFAULT 0,
                            claimed_at TEXT NOT NULL,
                            left_at TEXT,
                            UNIQUE(promo_id, user_id),
                            FOREIGN KEY (promo_id) REFERENCES channel_promotions(id) ON DELETE CASCADE,
                            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                        );

                        CREATE TABLE IF NOT EXISTS settings (
                            key TEXT PRIMARY KEY,
                            value TEXT NOT NULL
                        );
                        """
                    )

                    old_member_rows = conn.execute(
                        "SELECT * FROM products WHERE seller_id IS NOT NULL OR custom_price_text IS NOT NULL"
                    ).fetchall()
                    for r in old_member_rows:
                        if r["seller_id"] is not None:
                            conn.execute(
                                """
                                INSERT INTO member_listings (
                                    seller_id, seller_username, seller_name, name, description,
                                    photo_file_id, media_type, payment_method, custom_price_text, is_active, created_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    int(r["seller_id"]),
                                    r["seller_username"],
                                    str(r["seller_name"] or r["seller_id"]),
                                    str(r["name"]),
                                    str(r["description"]),
                                    r["photo_file_id"],
                                    str(r["media_type"] or "photo"),
                                    str(r["payment_method"] or "تواصل مع البائع"),
                                    str(r["custom_price_text"] or f"{r['price_points']} نقطة"),
                                    int(r["is_active"]),
                                    str(r["created_at"]),
                                ),
                            )
                    if old_member_rows:
                        conn.execute("DELETE FROM products WHERE seller_id IS NOT NULL OR custom_price_text IS NOT NULL")
                    conn.execute("DELETE FROM sections WHERE name = ?", ("📢 عروض الأعضاء",))

                    sec_cols = {r["name"] for r in conn.execute("PRAGMA table_info(sections)").fetchall()}
                    if "photo_file_id" not in sec_cols:
                        conn.execute("ALTER TABLE sections ADD COLUMN photo_file_id TEXT")
                    if "media_type" not in sec_cols:
                        conn.execute("ALTER TABLE sections ADD COLUMN media_type TEXT NOT NULL DEFAULT 'photo'")

                    user_cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
                    if "gems_balance" not in user_cols:
                        conn.execute("ALTER TABLE users ADD COLUMN gems_balance INTEGER NOT NULL DEFAULT 0")
                    if "earned_gems" not in user_cols:
                        conn.execute("ALTER TABLE users ADD COLUMN earned_gems INTEGER NOT NULL DEFAULT 0")
                    if "spent_gems" not in user_cols:
                        conn.execute("ALTER TABLE users ADD COLUMN spent_gems INTEGER NOT NULL DEFAULT 0")

                    prod_cols = {r["name"] for r in conn.execute("PRAGMA table_info(products)").fetchall()}
                    if "currency" not in prod_cols:
                        conn.execute("ALTER TABLE products ADD COLUMN currency TEXT NOT NULL DEFAULT 'points'")

                    ord_cols = {r["name"] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
                    if "currency" not in ord_cols:
                        conn.execute("ALTER TABLE orders ADD COLUMN currency TEXT NOT NULL DEFAULT 'points'")

                    conn.executescript(
                        """
                        CREATE TABLE IF NOT EXISTS gem_promo_codes (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            code TEXT NOT NULL UNIQUE,
                            gems INTEGER NOT NULL CHECK (gems > 0),
                            max_uses INTEGER NOT NULL CHECK (max_uses > 0),
                            used_count INTEGER NOT NULL DEFAULT 0 CHECK (used_count >= 0),
                            is_active INTEGER NOT NULL DEFAULT 1,
                            created_at TEXT NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS gem_promo_code_uses (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            promo_id INTEGER NOT NULL,
                            user_id INTEGER NOT NULL,
                            used_at TEXT NOT NULL,
                            UNIQUE(promo_id, user_id),
                            FOREIGN KEY (promo_id) REFERENCES gem_promo_codes(id) ON DELETE CASCADE,
                            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                        );
                        CREATE TABLE IF NOT EXISTS wheel_spins (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            user_id INTEGER NOT NULL,
                            slot_index INTEGER NOT NULL,
                            reward_points INTEGER NOT NULL,
                            created_at TEXT NOT NULL,
                            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                        );
                        CREATE TABLE IF NOT EXISTS reviews (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            user_id INTEGER NOT NULL,
                            rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
                            comment TEXT NOT NULL,
                            created_at TEXT NOT NULL,
                            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                        );
                        """
                    )

                    defaults = [
                        ("store_enabled", "1"),
                        ("referral_reward", str(DEFAULT_REFERRAL_REWARD)),
                        ("listing_fee", str(DEFAULT_LISTING_FEE)),
                        ("promo_cost_per_member", str(DEFAULT_PROMO_COST_PER_MEMBER)),
                        ("promo_reward_per_join", str(DEFAULT_PROMO_REWARD_PER_JOIN)),
                        ("support_contact", DEFAULT_SUPPORT_CONTACT),
                        ("feed_channel_chat_id", ""),
                        ("feed_channel_title", ""),
                        ("points_seller_username", DEFAULT_POINTS_SELLER_USERNAME),
                        ("gems_packages_json", json.dumps(DEFAULT_GEMS_PACKAGES, ensure_ascii=False)),
                        ("welcome_photo_file_id", ""),
                        ("welcome_media_type", "photo"),
                        ("welcome_text", ""),
                        ("p2g_points_per_gem", "3"),
                        ("g2p_points_per_gem", "1"),
                        ("wheel_spin_cost", "1"),
                    ]
                    for k, v in defaults:
                        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

                    conn.commit()

            await asyncio.to_thread(_run)

    async def get_setting(self, key: str, default: str = "") -> str:
        def _run() -> str:
            with self._connect_sync() as conn:
                row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
                return str(row["value"]) if row else default

        return await asyncio.to_thread(_run)

    async def set_setting(self, key: str, value: str) -> None:
        async with self._lock:
            def _run() -> None:
                with self._connect_sync() as conn:
                    conn.execute(
                        """
                        INSERT INTO settings (key, value) VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        """,
                        (key, value),
                    )
                    conn.commit()

            await asyncio.to_thread(_run)

    # ================= إدارة باقات وأسعار شراء الجواهر =================
    async def get_gems_packages(self) -> dict[str, list[dict[str, Any]]]:
        raw = await self.get_setting("gems_packages_json", "")
        if not raw:
            raw = await self.get_setting("points_packages_json", "")
        try:
            parsed = json.loads(raw) if raw else {}
            result: dict[str, list[dict[str, Any]]] = {}
            for m_key in GEMS_PAYMENT_METHODS:
                items = parsed.get(m_key)
                if isinstance(items, list):
                    normalized: list[dict[str, Any]] = []
                    for it in items:
                        if isinstance(it, dict):
                            amt = it.get("gems", it.get("points", 0))
                            normalized.append({"gems": int(amt), "price": str(it.get("price", ""))})
                    result[m_key] = normalized
                else:
                    result[m_key] = list(DEFAULT_GEMS_PACKAGES[m_key])
            return result
        except Exception:
            return {k: list(v) for k, v in DEFAULT_GEMS_PACKAGES.items()}

    async def save_gems_packages(self, packages: dict[str, list[dict[str, Any]]]) -> None:
        await self.set_setting("gems_packages_json", json.dumps(packages, ensure_ascii=False))

    async def get_points_seller_username(self) -> str:
        val = await self.get_setting("points_seller_username", DEFAULT_POINTS_SELLER_USERNAME)
        clean = normalize_telegram_username(val)
        return f"@{clean}" if clean else DEFAULT_POINTS_SELLER_USERNAME

    async def get_feed_channel(self) -> tuple[Optional[str], str]:
        ch_id = (await self.get_setting("feed_channel_chat_id", "")).strip()
        ch_title = (await self.get_setting("feed_channel_title", "")).strip()
        return (ch_id or None), ch_title

    async def set_feed_channel(self, chat_id: str, title: str) -> None:
        await self.set_setting("feed_channel_chat_id", chat_id.strip())
        await self.set_setting("feed_channel_title", title.strip()[:80])

    async def clear_feed_channel(self) -> None:
        await self.set_setting("feed_channel_chat_id", "")
        await self.set_setting("feed_channel_title", "")

    async def get_listing_fee(self) -> int:
        val = await self.get_setting("listing_fee", str(DEFAULT_LISTING_FEE))
        return int(val) if val.isdigit() else DEFAULT_LISTING_FEE

    async def get_promo_cost_per_member(self) -> int:
        val = await self.get_setting("promo_cost_per_member", str(DEFAULT_PROMO_COST_PER_MEMBER))
        return int(val) if val.isdigit() and int(val) > 0 else DEFAULT_PROMO_COST_PER_MEMBER

    async def get_promo_reward_per_join(self) -> int:
        val = await self.get_setting("promo_reward_per_join", str(DEFAULT_PROMO_REWARD_PER_JOIN))
        return int(val) if val.isdigit() and int(val) > 0 else DEFAULT_PROMO_REWARD_PER_JOIN

    # ================= الاشتراك الإجباري =================
    async def add_forced_channel(self, title: str, chat_target: str, join_url: str) -> tuple[bool, str]:
        clean_title = title.strip()[:80]
        clean_target = chat_target.strip()
        clean_url = join_url.strip()
        if not clean_title or not clean_target or not clean_url:
            return False, "بيانات القناة/المجموعة غير مكتملة."
        now = utc_now_str()
        async with self._lock:
            def _run() -> tuple[bool, str]:
                with self._connect_sync() as conn:
                    conn.execute(
                        """
                        INSERT INTO forced_channels (title, chat_target, join_url, is_active, created_at)
                        VALUES (?, ?, ?, 1, ?)
                        """,
                        (clean_title, clean_target, clean_url, now),
                    )
                    conn.commit()
                    return True, f"تمت إضافة «{clean_title}» إلى الاشتراك الإجباري."

            return await asyncio.to_thread(_run)

    async def get_forced_channels(self, active_only: bool = False) -> list[dict[str, Any]]:
        def _run() -> list[dict[str, Any]]:
            with self._connect_sync() as conn:
                sql = "SELECT * FROM forced_channels WHERE is_active = 1 ORDER BY id ASC" if active_only else "SELECT * FROM forced_channels ORDER BY id ASC"
                return [dict(r) for r in conn.execute(sql).fetchall()]

        return await asyncio.to_thread(_run)

    async def toggle_forced_channel(self, ch_id: int) -> None:
        async with self._lock:
            def _run() -> None:
                with self._connect_sync() as conn:
                    row = conn.execute("SELECT is_active FROM forced_channels WHERE id = ?", (ch_id,)).fetchone()
                    if row:
                        nxt = 0 if int(row["is_active"]) == 1 else 1
                        conn.execute("UPDATE forced_channels SET is_active = ? WHERE id = ?", (nxt, ch_id))
                        conn.commit()

            await asyncio.to_thread(_run)

    async def delete_forced_channel(self, ch_id: int) -> None:
        async with self._lock:
            def _run() -> None:
                with self._connect_sync() as conn:
                    conn.execute("DELETE FROM forced_channels WHERE id = ?", (ch_id,))
                    conn.commit()

            await asyncio.to_thread(_run)

    # ================= تمويل القنوات =================
    async def create_channel_promotion(
        self,
        owner_user_id: int,
        chat_id: int,
        title: str,
        join_url: str,
        target_members: int,
    ) -> dict[str, Any]:
        if target_members <= 0:
            return {"ok": False, "error": "عدد الأعضاء يجب أن يكون أكبر من 0."}

        now = utc_now_str()
        async with self._lock:
            def _run() -> dict[str, Any]:
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (owner_user_id,)).fetchone()
                        if not user or int(user["is_banned"]) == 1:
                            conn.rollback()
                            return {"ok": False, "error": "الحساب غير متاح."}

                        cost_row = conn.execute("SELECT value FROM settings WHERE key = 'promo_cost_per_member'").fetchone()
                        rew_row = conn.execute("SELECT value FROM settings WHERE key = 'promo_reward_per_join'").fetchone()
                        cost_per = int(cost_row["value"]) if cost_row and str(cost_row["value"]).isdigit() and int(cost_row["value"]) > 0 else DEFAULT_PROMO_COST_PER_MEMBER
                        rew_per = int(rew_row["value"]) if rew_row and str(rew_row["value"]).isdigit() and int(rew_row["value"]) > 0 else DEFAULT_PROMO_REWARD_PER_JOIN

                        total_cost = target_members * cost_per
                        bal = int(user["balance"])
                        if bal < total_cost:
                            conn.rollback()
                            return {
                                "ok": False,
                                "error": f"تمويل {target_members} عضو يتطلب <b>{total_cost}</b> نقطة (رصيدك الحالي: <b>{bal}</b> نقطة).",
                            }

                        new_bal = self._apply_points_delta_sync(
                            conn,
                            owner_user_id,
                            -total_cost,
                            "channel_promo",
                            f"تمويل قناة ({title}) لـ {target_members} عضو",
                            now,
                        )

                        cur = conn.execute(
                            """
                            INSERT INTO channel_promotions (
                                owner_user_id, chat_id, title, join_url, target_members,
                                completed_members, cost_per_member, reward_per_join, is_active, created_at
                            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, 1, ?)
                            """,
                            (owner_user_id, chat_id, title.strip()[:80], join_url.strip(), target_members, cost_per, rew_per, now),
                        )
                        promo_id = int(cur.lastrowid)
                        conn.commit()
                        row = dict(conn.execute("SELECT * FROM channel_promotions WHERE id = ?", (promo_id,)).fetchone())
                        return {
                            "ok": True,
                            "promo": row,
                            "total_cost": total_cost,
                            "new_balance": new_bal,
                        }
                    except Exception:
                        conn.rollback()
                        raise

            return await asyncio.to_thread(_run)

    async def get_available_channel_promotions_for_user(
        self, user_id: int, limit: int = 8, offset: int = 0
    ) -> tuple[list[dict[str, Any]], int]:
        def _run() -> tuple[list[dict[str, Any]], int]:
            with self._connect_sync() as conn:
                total = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) AS c
                        FROM channel_promotions p
                        WHERE p.is_active = 1
                          AND p.completed_members < p.target_members
                          AND NOT EXISTS (
                              SELECT 1 FROM channel_promotion_claims c
                              WHERE c.promo_id = p.id AND c.user_id = ? AND c.is_left = 0
                          )
                        """,
                        (user_id,),
                    ).fetchone()["c"]
                )
                rows = conn.execute(
                    """
                    SELECT p.*
                    FROM channel_promotions p
                    WHERE p.is_active = 1
                      AND p.completed_members < p.target_members
                      AND NOT EXISTS (
                          SELECT 1 FROM channel_promotion_claims c
                          WHERE c.promo_id = p.id AND c.user_id = ? AND c.is_left = 0
                      )
                    ORDER BY p.id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (user_id, limit, offset),
                ).fetchall()
                return [dict(r) for r in rows], total

        return await asyncio.to_thread(_run)

    async def get_claimed_active_promotions_for_user(self, user_id: int) -> list[dict[str, Any]]:
        def _run() -> list[dict[str, Any]]:
            with self._connect_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT c.id AS claim_id, c.promo_id, c.user_id, c.reward_points, c.is_left, c.claimed_at,
                           p.chat_id, p.title
                    FROM channel_promotion_claims c
                    JOIN channel_promotions p ON p.id = c.promo_id
                    WHERE c.user_id = ? AND c.is_left = 0
                    """,
                    (user_id,),
                ).fetchall()
                return [dict(r) for r in rows]

        return await asyncio.to_thread(_run)

    async def deduct_left_promotion_by_chat_and_user(self, chat_id: int, user_id: int) -> list[dict[str, Any]]:
        now = utc_now_str()
        async with self._lock:
            def _run() -> list[dict[str, Any]]:
                deducted_items: list[dict[str, Any]] = []
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        user_row = conn.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,)).fetchone()
                        if not user_row:
                            conn.rollback()
                            return []

                        claims = conn.execute(
                            """
                            SELECT c.id AS claim_id, c.promo_id, c.reward_points, c.claimed_at,
                                   p.title, p.completed_members, p.target_members
                            FROM channel_promotion_claims c
                            JOIN channel_promotions p ON p.id = c.promo_id
                            WHERE p.chat_id = ? AND c.user_id = ? AND c.is_left = 0
                            """,
                            (chat_id, user_id),
                        ).fetchall()

                        for cl in claims:
                            promo_id = int(cl["promo_id"])
                            claim_id = int(cl["claim_id"])
                            title = str(cl["title"])
                            claimed_at = str(cl["claimed_at"] or "")

                            if is_within_penalty_window(claimed_at):
                                penalty = PROMO_LEAVE_PENALTY_POINTS
                                conn.execute(
                                    "UPDATE channel_promotion_claims SET is_left = 1, left_at = ? WHERE id = ?",
                                    (now, claim_id),
                                )

                                new_comp = max(0, int(cl["completed_members"]) - 1)
                                reactivate = 1 if new_comp < int(cl["target_members"]) else 0
                                conn.execute(
                                    "UPDATE channel_promotions SET completed_members = ?, is_active = ? WHERE id = ?",
                                    (new_comp, reactivate, promo_id),
                                )

                                new_bal = self._apply_points_delta_sync(
                                    conn,
                                    user_id,
                                    -penalty,
                                    "leave_promo_channel",
                                    f"خصم {penalty} نقاط لمغادرة قناة ممولة قبل {PROMO_LEAVE_PENALTY_DAYS} أيام: {title}",
                                    now,
                                )
                                deducted_items.append(
                                    {
                                        "promo_id": promo_id,
                                        "title": title,
                                        "deducted": penalty,
                                        "new_balance": new_bal,
                                    }
                                )
                            else:
                                conn.execute(
                                    "UPDATE channel_promotion_claims SET is_left = 2, left_at = ? WHERE id = ?",
                                    (now, claim_id),
                                )

                        conn.commit()
                        return deducted_items
                    except Exception:
                        conn.rollback()
                        raise

            return await asyncio.to_thread(_run)

    async def get_channel_promotion(self, promo_id: int) -> Optional[dict[str, Any]]:
        def _run() -> Optional[dict[str, Any]]:
            with self._connect_sync() as conn:
                row = conn.execute("SELECT * FROM channel_promotions WHERE id = ?", (promo_id,)).fetchone()
                return dict(row) if row else None

        return await asyncio.to_thread(_run)

    async def claim_channel_promotion(self, promo_id: int, user_id: int) -> dict[str, Any]:
        now = utc_now_str()
        async with self._lock:
            def _run() -> dict[str, Any]:
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                        if not user or int(user["is_banned"]) == 1:
                            conn.rollback()
                            return {"ok": False, "error": "الحساب غير متاح."}

                        promo = conn.execute("SELECT * FROM channel_promotions WHERE id = ?", (promo_id,)).fetchone()
                        if not promo:
                            conn.rollback()
                            return {"ok": False, "error": "التمويل غير موجود."}

                        if int(promo["is_active"]) != 1 or int(promo["completed_members"]) >= int(promo["target_members"]):
                            conn.execute("UPDATE channel_promotions SET is_active = 0 WHERE id = ?", (promo_id,))
                            conn.commit()
                            return {"ok": False, "error": "اكتمل العدد المطلوب لهذا التمويل."}

                        existing_claim = conn.execute(
                            "SELECT id, is_left FROM channel_promotion_claims WHERE promo_id = ? AND user_id = ?",
                            (promo_id, user_id),
                        ).fetchone()

                        if existing_claim and int(existing_claim["is_left"]) != 1:
                            conn.rollback()
                            return {"ok": False, "error": "لقد حصلت مسبقاً على نقاط هذه القناة."}

                        rew = int(promo["reward_per_join"])
                        new_comp = int(promo["completed_members"]) + 1
                        new_active = 1 if new_comp < int(promo["target_members"]) else 0

                        if existing_claim and int(existing_claim["is_left"]) == 1:
                            conn.execute(
                                """
                                UPDATE channel_promotion_claims
                                SET reward_points = ?, is_left = 0, claimed_at = ?, left_at = NULL
                                WHERE id = ?
                                """,
                                (rew, now, int(existing_claim["id"])),
                            )
                        else:
                            conn.execute(
                                """
                                INSERT INTO channel_promotion_claims (promo_id, user_id, reward_points, is_left, claimed_at, left_at)
                                VALUES (?, ?, ?, 0, ?, NULL)
                                """,
                                (promo_id, user_id, rew, now),
                            )

                        conn.execute(
                            "UPDATE channel_promotions SET completed_members = ?, is_active = ? WHERE id = ?",
                            (new_comp, new_active, promo_id),
                        )
                        new_bal = self._apply_points_delta_sync(
                            conn,
                            user_id,
                            rew,
                            "earn_promo_channel",
                            f"انضمام لقناة ممولة: {promo['title']}",
                            now,
                        )
                        conn.commit()
                        return {
                            "ok": True,
                            "reward": rew,
                            "new_balance": new_bal,
                            "title": str(promo["title"]),
                            "completed": new_comp,
                            "target": int(promo["target_members"]),
                        }
                    except Exception:
                        conn.rollback()
                        raise

            return await asyncio.to_thread(_run)

    # ================= سوق الأعضاء المنفصل =================
    async def publish_member_listing(
        self,
        user_id: int,
        name: str,
        description: str,
        payment_method: str,
        custom_price_text: str,
        photo_file_id: Optional[str] = None,
        media_type: str = "photo",
    ) -> dict[str, Any]:
        clean_name = name.strip()
        clean_desc = description.strip()
        clean_method = payment_method.strip()
        clean_price = custom_price_text.strip()

        if len(clean_name) < 2 or len(clean_name) > 100:
            return {"ok": False, "error": "اسم الشيء يجب أن يكون بين حرفين و100 حرف."}
        if not clean_desc:
            return {"ok": False, "error": "يرجى إرسال وصف واضح للشيء."}
        if not clean_method:
            return {"ok": False, "error": "يرجى تحديد طريقة البيع."}
        if not clean_price:
            return {"ok": False, "error": "يرجى إدخال سعر البيع."}

        now = utc_now_str()
        async with self._lock:
            def _run() -> dict[str, Any]:
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        st = conn.execute("SELECT value FROM settings WHERE key = 'store_enabled'").fetchone()
                        if not st or str(st["value"]) != "1":
                            conn.rollback()
                            return {"ok": False, "error": "المتجر متوقف مؤقتاً."}

                        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                        if not user or int(user["is_banned"]) == 1:
                            conn.rollback()
                            return {"ok": False, "error": "الحساب غير متاح أو محظور."}

                        fee_row = conn.execute("SELECT value FROM settings WHERE key = 'listing_fee'").fetchone()
                        fee = int(fee_row["value"]) if fee_row and str(fee_row["value"]).isdigit() else DEFAULT_LISTING_FEE

                        bal = int(user["balance"])
                        if bal < fee:
                            conn.rollback()
                            return {
                                "ok": False,
                                "error": f"تحتاج إلى <b>{fee}</b> نقطة لعرض شيء للبيع، ورصيدك الحالي <b>{bal}</b> نقطة.",
                            }

                        new_bal = self._apply_points_delta_sync(
                            conn,
                            user_id,
                            -fee,
                            "listing_fee",
                            f"رسوم نشر في سوق الأعضاء: {clean_name}",
                            now,
                        )

                        seller_uname = normalize_telegram_username(str(user["username"]) if user["username"] else None)
                        seller_fname = str(user["full_name"])

                        cur = conn.execute(
                            """
                            INSERT INTO member_listings (
                                seller_id, seller_username, seller_name, name, description,
                                photo_file_id, media_type, payment_method, custom_price_text, is_active, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                            """,
                            (
                                user_id,
                                seller_uname,
                                seller_fname,
                                clean_name,
                                clean_desc,
                                photo_file_id,
                                media_type or "photo",
                                clean_method,
                                clean_price,
                                now,
                            ),
                        )
                        listing_id = int(cur.lastrowid)
                        conn.commit()
                        row = dict(conn.execute("SELECT * FROM member_listings WHERE id = ?", (listing_id,)).fetchone())
                        row["is_member_listing"] = True
                        return {
                            "ok": True,
                            "listing": row,
                            "fee": fee,
                            "new_balance": new_bal,
                        }
                    except Exception:
                        conn.rollback()
                        raise

            return await asyncio.to_thread(_run)

    async def get_member_listings_paginated(self, limit: int = 10, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        def _run() -> tuple[list[dict[str, Any]], int]:
            with self._connect_sync() as conn:
                total = int(conn.execute("SELECT COUNT(*) AS c FROM member_listings WHERE is_active = 1").fetchone()["c"])
                rows = conn.execute(
                    "SELECT * FROM member_listings WHERE is_active = 1 ORDER BY id DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
                return [dict(r) for r in rows], total

        return await asyncio.to_thread(_run)

    async def get_member_listing(self, listing_id: int) -> Optional[dict[str, Any]]:
        def _run() -> Optional[dict[str, Any]]:
            with self._connect_sync() as conn:
                row = conn.execute("SELECT * FROM member_listings WHERE id = ?", (listing_id,)).fetchone()
                return dict(row) if row else None

        return await asyncio.to_thread(_run)

    async def delete_member_listing(self, listing_id: int, requester_id: int) -> tuple[bool, str]:
        async with self._lock:
            def _run() -> tuple[bool, str]:
                with self._connect_sync() as conn:
                    item = conn.execute("SELECT * FROM member_listings WHERE id = ?", (listing_id,)).fetchone()
                    if not item:
                        return False, "العرض غير موجود أو تم حذفه مسبقاً."
                    seller_id = int(item["seller_id"])
                    if requester_id != OWNER_ID and seller_id != requester_id:
                        return False, "لا تملك صلاحية حذف هذا العرض."
                    conn.execute("DELETE FROM member_listings WHERE id = ?", (listing_id,))
                    conn.commit()
                    return True, "تم حذف العرض من سوق الأعضاء بنجاح."

            return await asyncio.to_thread(_run)

    async def is_store_enabled(self) -> bool:
        return (await self.get_setting("store_enabled", "1")) == "1"

    async def get_referral_reward(self) -> int:
        val = await self.get_setting("referral_reward", str(DEFAULT_REFERRAL_REWARD))
        return int(val) if val.isdigit() else DEFAULT_REFERRAL_REWARD

    async def create_promo_code(self, code: str, points: int, max_uses: int) -> tuple[bool, str, Optional[dict[str, Any]]]:
        clean_code = code.strip()
        if not clean_code or len(clean_code) > 40 or any(ch.isspace() for ch in clean_code):
            return False, "الكود يجب أن يكون بدون مسافات وطوله بين 1 و40 حرفاً.", None
        if points <= 0 or max_uses <= 0:
            return False, "عدد النقاط وعدد الأشخاص يجب أن يكون أكبر من 0.", None

        now = utc_now_str()
        async with self._lock:
            def _run() -> tuple[bool, str, Optional[dict[str, Any]]]:
                with self._connect_sync() as conn:
                    exists = conn.execute(
                        "SELECT id FROM promo_codes WHERE LOWER(code) = LOWER(?)",
                        (clean_code,),
                    ).fetchone()
                    if exists:
                        return False, f"الكود «{clean_code}» موجود مسبقاً.", None

                    cur = conn.execute(
                        """
                        INSERT INTO promo_codes (code, points, max_uses, used_count, is_active, created_at)
                        VALUES (?, ?, ?, 0, 1, ?)
                        """,
                        (clean_code, points, max_uses, now),
                    )
                    conn.commit()
                    row = dict(conn.execute("SELECT * FROM promo_codes WHERE id = ?", (cur.lastrowid,)).fetchone())
                    return True, "تم إنشاء كود النقاط بنجاح.", row

            return await asyncio.to_thread(_run)

    async def get_promo_codes(self) -> list[dict[str, Any]]:
        def _run() -> list[dict[str, Any]]:
            with self._connect_sync() as conn:
                rows = conn.execute("SELECT * FROM promo_codes ORDER BY id DESC").fetchall()
                return [dict(r) for r in rows]

        return await asyncio.to_thread(_run)

    async def delete_promo_code(self, promo_id: int) -> bool:
        async with self._lock:
            def _run() -> bool:
                with self._connect_sync() as conn:
                    cur = conn.execute("DELETE FROM promo_codes WHERE id = ?", (promo_id,))
                    conn.commit()
                    return cur.rowcount > 0

            return await asyncio.to_thread(_run)

    async def redeem_promo_code(self, user_id: int, raw_code: str) -> dict[str, Any]:
        clean_code = raw_code.strip()
        if not clean_code:
            return {"ok": False, "error": "أدخل كوداً صالحاً."}

        now = utc_now_str()
        async with self._lock:
            def _run() -> dict[str, Any]:
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                        if not user or int(user["is_banned"]) == 1:
                            conn.rollback()
                            return {"ok": False, "error": "الحساب غير متاح أو محظور."}

                        promo = conn.execute(
                            "SELECT * FROM promo_codes WHERE LOWER(code) = LOWER(?)",
                            (clean_code,),
                        ).fetchone()
                        if not promo:
                            conn.rollback()
                            return {"ok": False, "error": "الكود غير موجود."}

                        if int(promo["is_active"]) != 1:
                            conn.rollback()
                            return {"ok": False, "error": "هذا الكود غير نشط."}

                        used_cnt = int(promo["used_count"])
                        max_u = int(promo["max_uses"])
                        if used_cnt >= max_u:
                            conn.rollback()
                            return {"ok": False, "error": "تم استنفاد العدد المسموح لهذا الكود."}

                        already_used = conn.execute(
                            "SELECT id FROM promo_code_uses WHERE promo_id = ? AND user_id = ?",
                            (int(promo["id"]), user_id),
                        ).fetchone()
                        if already_used:
                            conn.rollback()
                            return {"ok": False, "error": "لقد استخدمت هذا الكود مسبقاً."}

                        pts = int(promo["points"])
                        new_used = used_cnt + 1
                        new_active = 1 if new_used < max_u else 0

                        conn.execute(
                            "INSERT INTO promo_code_uses (promo_id, user_id, used_at) VALUES (?, ?, ?)",
                            (int(promo["id"]), user_id, now),
                        )
                        conn.execute(
                            "UPDATE promo_codes SET used_count = ?, is_active = ? WHERE id = ?",
                            (new_used, new_active, int(promo["id"])),
                        )
                        new_bal = self._apply_points_delta_sync(
                            conn,
                            user_id,
                            pts,
                            "promo_code",
                            f"استخدام كود نقاط: {promo['code']}",
                            now,
                        )
                        conn.commit()
                        return {
                            "ok": True,
                            "code": str(promo["code"]),
                            "points": pts,
                            "new_balance": new_bal,
                            "used_count": new_used,
                            "max_uses": max_u,
                        }
                    except Exception:
                        conn.rollback()
                        raise

            return await asyncio.to_thread(_run)

    async def register_or_update_user(
        self,
        user_id: int,
        username: Optional[str],
        full_name: str,
        referrer_candidate: Optional[int] = None,
    ) -> dict[str, Any]:
        clean_name = (full_name or "مستخدم").strip()[:120]
        clean_username = normalize_telegram_username(username)
        now = utc_now_str()
        initial_verified = 1 if user_id == OWNER_ID else 0

        async with self._lock:
            def _run() -> dict[str, Any]:
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        existing = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                        if not existing:
                            valid_ref: Optional[int] = None
                            if referrer_candidate and referrer_candidate != user_id:
                                ref_row = conn.execute(
                                    "SELECT user_id, is_banned, is_verified FROM users WHERE user_id = ?",
                                    (referrer_candidate,),
                                ).fetchone()
                                if ref_row and int(ref_row["is_banned"]) == 0 and int(ref_row["is_verified"]) == 1:
                                    valid_ref = int(ref_row["user_id"])

                            conn.execute(
                                """
                                INSERT INTO users (
                                    user_id, username, full_name, balance, earned_points, spent_points,
                                    referrer_id, referral_rewarded, is_verified, is_banned, created_at
                                ) VALUES (?, ?, ?, 0, 0, 0, ?, 0, ?, 0, ?)
                                """,
                                (user_id, clean_username, clean_name, valid_ref, initial_verified, now),
                            )
                        else:
                            conn.execute(
                                "UPDATE users SET username = ?, full_name = ? WHERE user_id = ?",
                                (clean_username, clean_name, user_id),
                            )
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise

                    user_row = dict(conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone())
                    return {"user": user_row, "referral": {"rewarded": False, "referrer_id": None, "reward_points": 0}}

            return await asyncio.to_thread(_run)

    async def mark_user_verified_and_reward_ref(self, user_id: int) -> dict[str, Any]:
        now = utc_now_str()
        async with self._lock:
            def _run() -> dict[str, Any]:
                ref_outcome: dict[str, Any] = {"rewarded": False, "referrer_id": None, "reward_points": 0}
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                        if not user:
                            conn.rollback()
                            return {"user": None, "referral": ref_outcome}

                        conn.execute("UPDATE users SET is_verified = 1 WHERE user_id = ?", (user_id,))
                        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()

                        ref_id = user["referrer_id"]
                        if ref_id is not None and int(user["referral_rewarded"]) == 0 and int(user["is_banned"]) == 0:
                            referrer_id = int(ref_id)
                            ref_row = conn.execute(
                                "SELECT user_id, is_banned, is_verified FROM users WHERE user_id = ?",
                                (referrer_id,),
                            ).fetchone()
                            if ref_row and int(ref_row["is_banned"]) == 0 and int(ref_row["is_verified"]) == 1:
                                rew_row = conn.execute("SELECT value FROM settings WHERE key = 'referral_reward'").fetchone()
                                reward = int(rew_row["value"]) if rew_row and str(rew_row["value"]).isdigit() else DEFAULT_REFERRAL_REWARD
                                already = conn.execute("SELECT id FROM referrals WHERE referred_id = ?", (user_id,)).fetchone()
                                if not already and reward > 0:
                                    conn.execute(
                                        """
                                        INSERT INTO referrals (referrer_id, referred_id, reward_points, status, created_at)
                                        VALUES (?, ?, ?, 'rewarded', ?)
                                        """,
                                        (referrer_id, user_id, reward, now),
                                    )
                                    self._apply_points_delta_sync(
                                        conn,
                                        referrer_id,
                                        reward,
                                        "earn_referral",
                                        f"مكافأة إحالة الصديق {user_id}",
                                        now,
                                    )
                                    conn.execute("UPDATE users SET referral_rewarded = 1 WHERE user_id = ?", (user_id,))
                                    ref_outcome = {"rewarded": True, "referrer_id": referrer_id, "reward_points": reward}

                        conn.commit()
                        updated = dict(conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone())
                        return {"user": updated, "referral": ref_outcome}
                    except Exception:
                        conn.rollback()
                        raise

            return await asyncio.to_thread(_run)

    async def get_user(self, user_id: int) -> Optional[dict[str, Any]]:
        def _run() -> Optional[dict[str, Any]]:
            with self._connect_sync() as conn:
                row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                return dict(row) if row else None

        return await asyncio.to_thread(_run)

    async def get_users_ranked_paginated(self, limit: int = 20, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        def _run() -> tuple[list[dict[str, Any]], int]:
            with self._connect_sync() as conn:
                total = int(conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"])
                rows = conn.execute(
                    "SELECT * FROM users ORDER BY balance DESC, earned_points DESC, user_id ASC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
                return [dict(r) for r in rows], total

        return await asyncio.to_thread(_run)

    async def get_all_user_ids(self) -> list[int]:
        def _run() -> list[int]:
            with self._connect_sync() as conn:
                rows = conn.execute("SELECT user_id FROM users WHERE is_banned = 0 AND is_verified = 1").fetchall()
                return [int(r["user_id"]) for r in rows]

        return await asyncio.to_thread(_run)

    async def get_user_transactions(self, user_id: int, limit: int = 12) -> list[dict[str, Any]]:
        def _run() -> list[dict[str, Any]]:
            with self._connect_sync() as conn:
                rows = conn.execute(
                    "SELECT * FROM transactions WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                    (user_id, limit),
                ).fetchall()
                return [dict(r) for r in rows]

        return await asyncio.to_thread(_run)

    async def get_user_referral_count(self, user_id: int) -> int:
        def _run() -> int:
            with self._connect_sync() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM referrals WHERE referrer_id = ? AND status = 'rewarded'",
                    (user_id,),
                ).fetchone()
                return int(row["c"]) if row else 0

        return await asyncio.to_thread(_run)

    async def create_section(self, name: str) -> tuple[bool, str]:
        clean = name.strip()
        if len(clean) < 2 or len(clean) > 80:
            return False, "اسم القسم يجب أن يكون بين حرفين و80 حرفاً."
        now = utc_now_str()

        async with self._lock:
            def _run() -> tuple[bool, str]:
                with self._connect_sync() as conn:
                    try:
                        nxt = int(conn.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 AS m FROM sections").fetchone()["m"])
                        conn.execute(
                            "INSERT INTO sections (name, is_active, sort_order, created_at) VALUES (?, 1, ?, ?)",
                            (clean, nxt, now),
                        )
                        conn.commit()
                        return True, f"تم إنشاء القسم «{clean}»."
                    except sqlite3.IntegrityError:
                        return False, "هذا القسم موجود مسبقاً."

            return await asyncio.to_thread(_run)

    async def get_sections(self, active_only: bool = False) -> list[dict[str, Any]]:
        def _run() -> list[dict[str, Any]]:
            with self._connect_sync() as conn:
                sql = "SELECT * FROM sections WHERE is_active = 1 ORDER BY sort_order ASC, id ASC" if active_only else "SELECT * FROM sections ORDER BY sort_order ASC, id ASC"
                return [dict(r) for r in conn.execute(sql).fetchall()]

        return await asyncio.to_thread(_run)

    async def get_section(self, section_id: int) -> Optional[dict[str, Any]]:
        def _run() -> Optional[dict[str, Any]]:
            with self._connect_sync() as conn:
                row = conn.execute("SELECT * FROM sections WHERE id = ?", (section_id,)).fetchone()
                return dict(row) if row else None

        return await asyncio.to_thread(_run)

    async def update_section_name(self, section_id: int, new_name: str) -> tuple[bool, str]:
        clean = new_name.strip()
        if len(clean) < 2 or len(clean) > 80:
            return False, "الاسم غير صالح."

        async with self._lock:
            def _run() -> tuple[bool, str]:
                with self._connect_sync() as conn:
                    try:
                        cur = conn.execute("UPDATE sections SET name = ? WHERE id = ?", (clean, section_id))
                        conn.commit()
                        return (True, "تم تعديل الاسم.") if cur.rowcount else (False, "القسم غير موجود.")
                    except sqlite3.IntegrityError:
                        return False, "الاسم مستخدم لقسم آخر."

            return await asyncio.to_thread(_run)

    async def update_section_media(
        self, section_id: int, photo_file_id: Optional[str], media_type: str = "photo"
    ) -> bool:
        async with self._lock:
            def _run() -> bool:
                with self._connect_sync() as conn:
                    cur = conn.execute(
                        "UPDATE sections SET photo_file_id = ?, media_type = ? WHERE id = ?",
                        (photo_file_id, media_type or "photo", section_id),
                    )
                    conn.commit()
                    return cur.rowcount > 0

            return await asyncio.to_thread(_run)

    async def toggle_section(self, section_id: int) -> Optional[bool]:
        async with self._lock:
            def _run() -> Optional[bool]:
                with self._connect_sync() as conn:
                    row = conn.execute("SELECT is_active FROM sections WHERE id = ?", (section_id,)).fetchone()
                    if not row:
                        return None
                    new_v = 0 if int(row["is_active"]) == 1 else 1
                    conn.execute("UPDATE sections SET is_active = ? WHERE id = ?", (new_v, section_id))
                    conn.commit()
                    return bool(new_v)

            return await asyncio.to_thread(_run)

    async def delete_section(self, section_id: int) -> bool:
        async with self._lock:
            def _run() -> bool:
                with self._connect_sync() as conn:
                    cur = conn.execute("DELETE FROM sections WHERE id = ?", (section_id,))
                    conn.commit()
                    return cur.rowcount > 0

            return await asyncio.to_thread(_run)

    async def create_product(
        self,
        section_id: int,
        name: str,
        description: str,
        price_points: int,
        stock_qty: int,
        is_unlimited_qty: bool,
        delivery_type: str,
        visibility: str,
        photo_file_id: Optional[str] = None,
        media_type: str = "photo",
        delivery_handler_username: Optional[str] = None,
        currency: str = "points",
    ) -> tuple[bool, str, Optional[dict[str, Any]]]:
        clean_name = name.strip()
        clean_desc = description.strip()
        clean_handler = normalize_telegram_username(delivery_handler_username)
        clean_currency = "gems" if currency == "gems" else "points"
        if len(clean_name) < 2 or price_points <= 0:
            return False, "بيانات المنتج غير صالحة.", None
        if not is_unlimited_qty and stock_qty <= 0:
            return False, "كمية المنتج يجب أن تكون أكبر من 0 أو لانهائية.", None

        code = f"PM-{uuid.uuid4().hex[:8].upper()}" if visibility == "completely_hidden" else None
        now = utc_now_str()
        unlim_int = 1 if is_unlimited_qty else 0
        qty_val = -1 if is_unlimited_qty else stock_qty

        async with self._lock:
            def _run() -> tuple[bool, str, Optional[dict[str, Any]]]:
                with self._connect_sync() as conn:
                    sec_row = conn.execute("SELECT id, name FROM sections WHERE id = ?", (section_id,)).fetchone()
                    if not sec_row:
                        return False, "القسم غير موجود.", None
                    cur = conn.execute(
                        """
                        INSERT INTO products (
                            section_id, seller_id, seller_username, seller_name,
                            payment_method, custom_price_text,
                            name, description, photo_file_id, media_type, price_points, currency,
                            stock_qty, is_unlimited_qty,
                            delivery_type, delivery_handler_username, visibility, special_code, is_active, created_at
                        ) VALUES (?, NULL, NULL, NULL, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                        """,
                        (
                            section_id,
                            clean_name,
                            clean_desc,
                            photo_file_id,
                            media_type or "photo",
                            max(0, price_points),
                            clean_currency,
                            qty_val,
                            unlim_int,
                            delivery_type,
                            clean_handler,
                            visibility,
                            code,
                            now,
                        ),
                    )
                    conn.commit()
                    row = dict(conn.execute("SELECT * FROM products WHERE id = ?", (cur.lastrowid,)).fetchone())
                    row["section_name"] = str(sec_row["name"])
                    return True, "تمت إضافة المنتج بنجاح.", row

            return await asyncio.to_thread(_run)

    async def get_product(self, product_id: int) -> Optional[dict[str, Any]]:
        def _run() -> Optional[dict[str, Any]]:
            with self._connect_sync() as conn:
                row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
                return dict(row) if row else None

        return await asyncio.to_thread(_run)

    async def get_product_by_code(self, code: str) -> Optional[dict[str, Any]]:
        def _run() -> Optional[dict[str, Any]]:
            with self._connect_sync() as conn:
                row = conn.execute("SELECT * FROM products WHERE UPPER(special_code) = ?", (code.strip().upper(),)).fetchone()
                return dict(row) if row else None

        return await asyncio.to_thread(_run)

    async def get_storefront_products(self, section_id: int) -> list[dict[str, Any]]:
        def _run() -> list[dict[str, Any]]:
            with self._connect_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT p.* FROM products p
                    WHERE p.section_id = ?
                      AND p.is_active = 1
                      AND p.visibility IN ('public', 'hidden_details')
                      AND (p.is_unlimited_qty = 1 OR p.stock_qty > 0)
                    ORDER BY p.id DESC
                    """,
                    (section_id,),
                ).fetchall()
                return [dict(r) for r in rows]

        return await asyncio.to_thread(_run)

    async def get_all_products(self) -> list[dict[str, Any]]:
        def _run() -> list[dict[str, Any]]:
            with self._connect_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT p.*, s.name AS section_name
                    FROM products p JOIN sections s ON p.section_id = s.id
                    ORDER BY p.id DESC
                    """
                ).fetchall()
                return [dict(r) for r in rows]

        return await asyncio.to_thread(_run)

    async def update_product_quantity(self, product_id: int, stock_qty: int, is_unlimited: bool) -> tuple[bool, str]:
        if not is_unlimited and stock_qty < 0:
            return False, "الكمية غير صالحة."
        async with self._lock:
            def _run() -> tuple[bool, str]:
                with self._connect_sync() as conn:
                    prod = conn.execute("SELECT id FROM products WHERE id = ?", (product_id,)).fetchone()
                    if not prod:
                        return False, "المنتج غير موجود."
                    unlim_int = 1 if is_unlimited else 0
                    qty_val = -1 if is_unlimited else stock_qty
                    active_val = 1 if (is_unlimited or stock_qty > 0) else 0
                    conn.execute(
                        "UPDATE products SET stock_qty = ?, is_unlimited_qty = ?, is_active = ? WHERE id = ?",
                        (qty_val, unlim_int, active_val, product_id),
                    )
                    conn.commit()
                    return True, "تم تحديث كمية المنتج بنجاح."

            return await asyncio.to_thread(_run)

    async def update_product(self, product_id: int, field: str, value: Any) -> tuple[bool, str]:
        allowed_fields = {
            "name",
            "description",
            "photo_file_id",
            "media_type",
            "price_points",
            "currency",
            "delivery_handler_username",
            "visibility",
            "is_active",
        }
        if field not in allowed_fields:
            return False, "حقل غير مسموح."

        async with self._lock:
            def _run() -> tuple[bool, str]:
                with self._connect_sync() as conn:
                    prod = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
                    if not prod:
                        return False, "المنتج غير موجود."
                    extra = ""
                    clean_val = value
                    if field == "delivery_handler_username":
                        clean_val = normalize_telegram_username(str(value or ""))
                        if not clean_val:
                            return False, "أدخل يوزراً صحيحاً يبدأ بـ @ أو بحروف/أرقام إنجليزية."
                    params: list[Any] = [clean_val]
                    if field == "visibility":
                        if clean_val == "completely_hidden":
                            extra = ", special_code = ?"
                            params.append(prod["special_code"] or f"PM-{uuid.uuid4().hex[:8].upper()}")
                        else:
                            extra = ", special_code = NULL"
                    params.append(product_id)
                    conn.execute(f"UPDATE products SET {field} = ?{extra} WHERE id = ?", tuple(params))
                    conn.commit()
                    return True, "تم التحديث بنجاح."

            return await asyncio.to_thread(_run)

    async def delete_product(self, product_id: int) -> bool:
        async with self._lock:
            def _run() -> bool:
                with self._connect_sync() as conn:
                    conn.execute("DELETE FROM inventory WHERE product_id = ?", (product_id,))
                    cur = conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
                    conn.commit()
                    return cur.rowcount > 0

            return await asyncio.to_thread(_run)

    async def add_inventory(self, product_id: int, items: list[str]) -> tuple[bool, str, int]:
        cleaned = [x for x in items if x.strip()]
        if not cleaned:
            return False, "لا توجد عناصر صالحة.", 0
        now = utc_now_str()

        async with self._lock:
            def _run() -> tuple[bool, str, int]:
                with self._connect_sync() as conn:
                    if not conn.execute("SELECT id FROM products WHERE id = ?", (product_id,)).fetchone():
                        return False, "المنتج غير موجود.", 0
                    for item in cleaned:
                        conn.execute(
                            "INSERT INTO inventory (product_id, delivery_data, is_sold, created_at) VALUES (?, ?, 0, ?)",
                            (product_id, item, now),
                        )
                    conn.commit()
                    return True, f"تمت إضافة {len(cleaned)} عنصر تسليم مخفي لحين الشراء.", len(cleaned)

            return await asyncio.to_thread(_run)

    async def get_inventory_counts(self, product_id: int) -> dict[str, int]:
        def _run() -> dict[str, int]:
            with self._connect_sync() as conn:
                av = int(conn.execute("SELECT COUNT(*) AS c FROM inventory WHERE product_id = ? AND is_sold = 0", (product_id,)).fetchone()["c"])
                so = int(conn.execute("SELECT COUNT(*) AS c FROM inventory WHERE product_id = ? AND is_sold = 1", (product_id,)).fetchone()["c"])
                return {"available": av, "sold": so}

        return await asyncio.to_thread(_run)

    async def create_purchase(self, user_id: int, product_id: int, allow_hidden: bool = False) -> dict[str, Any]:
        now = utc_now_str()
        order_uid = f"ORD-{uuid.uuid4().hex[:10].upper()}"

        async with self._lock:
            def _run() -> dict[str, Any]:
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        st = conn.execute("SELECT value FROM settings WHERE key = 'store_enabled'").fetchone()
                        if not st or str(st["value"]) != "1":
                            conn.rollback()
                            return {"ok": False, "error": "المتجر متوقف مؤقتاً."}

                        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                        if not user or int(user["is_banned"]) == 1:
                            conn.rollback()
                            return {"ok": False, "error": "الحساب غير متاح."}

                        prod = conn.execute(
                            """
                            SELECT p.*, s.is_active AS sec_active, s.name AS sec_name
                            FROM products p JOIN sections s ON p.section_id = s.id
                            WHERE p.id = ?
                            """,
                            (product_id,),
                        ).fetchone()
                        if not prod or int(prod["is_active"]) != 1 or int(prod["sec_active"]) != 1:
                            conn.rollback()
                            return {"ok": False, "error": "هذا المنتج غير متاح حالياً."}

                        is_unlimited = int(prod["is_unlimited_qty"] or 0) == 1
                        cur_qty = int(prod["stock_qty"] or 0)
                        if not is_unlimited and cur_qty <= 0:
                            conn.rollback()
                            return {"ok": False, "error": "نفدت كمية هذا المنتج."}

                        if prod["visibility"] == "completely_hidden" and not allow_hidden:
                            conn.rollback()
                            return {"ok": False, "error": "يتطلب رمزاً خاصاً للشراء."}

                        currency = str(prod["currency"] or "points")
                        price = int(prod["price_points"])
                        bal = int(user["balance"])
                        gems = int(user["gems_balance"] or 0)

                        if currency == "gems":
                            if gems < price:
                                conn.rollback()
                                return {"ok": False, "error": f"رصيد الجواهر غير كافٍ ({gems} / {price} 💎)."}
                        else:
                            if bal < price:
                                conn.rollback()
                                return {"ok": False, "error": f"رصيد النقاط غير كافٍ ({bal} / {price} نقطة)."}

                        prod_name = str(prod["name"])
                        del_type = str(prod["delivery_type"])
                        handler_username = normalize_telegram_username(
                            str(prod["delivery_handler_username"]) if prod["delivery_handler_username"] else None
                        )
                        delivery_content: Optional[str] = None
                        status = "pending"

                        if del_type == "auto":
                            inv_rows = conn.execute(
                                "SELECT id, delivery_data FROM inventory WHERE product_id = ? AND is_sold = 0 ORDER BY id ASC",
                                (product_id,),
                            ).fetchall()
                            if not inv_rows:
                                conn.rollback()
                                return {"ok": False, "error": "لا يتوفر محتوى تسليم تلقائي لهذا المنتج حالياً."}

                            if is_unlimited:
                                delivery_content = "\n\n".join(str(r["delivery_data"]) for r in inv_rows)
                            else:
                                chosen = inv_rows[0]
                                delivery_content = str(chosen["delivery_data"])
                                conn.execute("DELETE FROM inventory WHERE id = ?", (int(chosen["id"]),))

                            status = "completed"

                        new_bal = bal
                        new_gems = gems
                        if currency == "gems":
                            new_gems = self._apply_gems_delta_sync(conn, user_id, -price)
                        else:
                            new_bal = self._apply_points_delta_sync(
                                conn,
                                user_id,
                                -price,
                                "purchase",
                                f"شراء: {prod_name}",
                                now,
                            )

                        remaining_qty: Optional[int] = None
                        if not is_unlimited:
                            remaining_qty = max(0, cur_qty - 1)
                            if remaining_qty == 0:
                                conn.execute(
                                    "UPDATE products SET stock_qty = 0, is_active = 0 WHERE id = ?",
                                    (product_id,),
                                )
                            else:
                                conn.execute(
                                    "UPDATE products SET stock_qty = ? WHERE id = ?",
                                    (remaining_qty, product_id),
                                )

                        ord_cur = conn.execute(
                            """
                            INSERT INTO orders (
                                order_uid, user_id, product_id, product_name, price_points, currency, delivery_type,
                                delivery_handler_username, delivery_content, status, admin_note, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                            """,
                            (
                                order_uid,
                                user_id,
                                product_id,
                                prod_name,
                                price,
                                currency,
                                del_type,
                                handler_username,
                                delivery_content,
                                status,
                                now,
                                now,
                            ),
                        )
                        order_id = int(ord_cur.lastrowid)
                        if currency == "points":
                            conn.execute(
                                "UPDATE transactions SET related_order_id = ? WHERE id = last_insert_rowid()",
                                (order_id,),
                            )
                        conn.commit()
                        return {
                            "ok": True,
                            "order_id": order_id,
                            "order_uid": order_uid,
                            "product_name": prod_name,
                            "price_points": price,
                            "currency": currency,
                            "delivery_type": del_type,
                            "delivery_handler_username": handler_username,
                            "delivery_content": delivery_content,
                            "new_balance": new_bal,
                            "new_gems": new_gems,
                            "is_unlimited_qty": is_unlimited,
                            "remaining_qty": remaining_qty,
                        }
                    except Exception:
                        conn.rollback()
                        raise

            return await asyncio.to_thread(_run)

    async def approve_order(self, order_id: int, content: str) -> tuple[bool, str, Optional[dict[str, Any]]]:
        clean = content.strip("\r\n")
        if not clean.strip():
            return False, "محتوى التسليم مطلوب.", None
        now = utc_now_str()

        async with self._lock:
            def _run() -> tuple[bool, str, Optional[dict[str, Any]]]:
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
                        if not order:
                            conn.rollback()
                            return False, "الطلب غير موجود.", None
                        if str(order["status"]) != "pending":
                            conn.rollback()
                            return False, "تمت معالجة هذا الطلب مسبقاً.", None
                        conn.execute(
                            "UPDATE orders SET status = 'completed', delivery_content = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
                            (clean, now, order_id),
                        )
                        conn.commit()
                        return True, "تم قبول الطلب وتسليمه للمشتري.", dict(order)
                    except Exception:
                        conn.rollback()
                        raise

            return await asyncio.to_thread(_run)

    async def reject_order(self, order_id: int, reason: str) -> tuple[bool, str, Optional[dict[str, Any]]]:
        clean_reason = reason.strip() or "مرفوض من الإدارة"
        now = utc_now_str()

        async with self._lock:
            def _run() -> tuple[bool, str, Optional[dict[str, Any]]]:
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
                        if not order:
                            conn.rollback()
                            return False, "الطلب غير موجود.", None
                        if str(order["status"]) != "pending":
                            conn.rollback()
                            return False, "تمت معالجة هذا الطلب مسبقاً.", None

                        conn.execute(
                            "UPDATE orders SET status = 'rejected', admin_note = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
                            (clean_reason, now, order_id),
                        )

                        if order["product_id"] is not None:
                            prod = conn.execute(
                                "SELECT id, stock_qty, is_unlimited_qty FROM products WHERE id = ?",
                                (int(order["product_id"]),),
                            ).fetchone()
                            if prod and int(prod["is_unlimited_qty"] or 0) == 0:
                                restored_qty = max(0, int(prod["stock_qty"] or 0)) + 1
                                conn.execute(
                                    "UPDATE products SET stock_qty = ?, is_active = 1 WHERE id = ?",
                                    (restored_qty, int(prod["id"])),
                                )

                        amt = int(order["price_points"])
                        uid = int(order["user_id"])
                        currency = str(order["currency"] or "points")
                        if amt > 0:
                            if currency == "gems":
                                self._apply_gems_delta_sync(conn, uid, amt)
                            else:
                                self._apply_points_delta_sync(
                                    conn,
                                    uid,
                                    amt,
                                    "refund",
                                    f"إرجاع نقاط طلب مرفوض ({order['order_uid']}): {clean_reason}",
                                    now,
                                    related_order_id=order_id,
                                )
                        conn.commit()
                        return True, "تم رفض الطلب وإعادة الرصيد.", dict(order)
                    except Exception:
                        conn.rollback()
                        raise

            return await asyncio.to_thread(_run)

    async def get_user_orders(self, user_id: int, limit: int = 12) -> list[dict[str, Any]]:
        def _run() -> list[dict[str, Any]]:
            with self._connect_sync() as conn:
                rows = conn.execute(
                    "SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                    (user_id, limit),
                ).fetchall()
                return [dict(r) for r in rows]

        return await asyncio.to_thread(_run)

    async def get_pending_orders(self, limit: int = 15) -> list[dict[str, Any]]:
        def _run() -> list[dict[str, Any]]:
            with self._connect_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT o.*, u.full_name, u.username
                    FROM orders o JOIN users u ON o.user_id = u.user_id
                    WHERE o.status = 'pending' ORDER BY o.id ASC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                return [dict(r) for r in rows]

        return await asyncio.to_thread(_run)

    # ================= الجواهر والتحويل وأكواد الجواهر =================
    async def get_swap_rates(self) -> dict[str, int]:
        p2g_raw = await self.get_setting("p2g_points_per_gem", "3")
        g2p_raw = await self.get_setting("g2p_points_per_gem", "1")
        p2g = int(p2g_raw) if p2g_raw.isdigit() and int(p2g_raw) > 0 else 3
        g2p = int(g2p_raw) if g2p_raw.isdigit() and int(g2p_raw) > 0 else 1
        return {"p2g_points": p2g, "g2p_points": g2p}

    async def exchange_points_to_gems(self, user_id: int, gems_wanted: int) -> dict[str, Any]:
        if gems_wanted <= 0:
            return {"ok": False, "error": "أدخل عدداً أكبر من 0."}
        rates = await self.get_swap_rates()
        p2g_points = rates["p2g_points"]
        points_needed = gems_wanted * p2g_points
        now = utc_now_str()
        async with self._lock:
            def _run() -> dict[str, Any]:
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        u = conn.execute("SELECT balance, gems_balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
                        if not u or int(u["balance"]) < points_needed:
                            conn.rollback()
                            return {
                                "ok": False,
                                "error": f"رصيدك غير كافٍ. تحتاج إلى <b>{points_needed}</b> نقطة للحصول على <b>{gems_wanted}</b> جوهرة.",
                            }
                        new_pts = self._apply_points_delta_sync(
                            conn,
                            user_id,
                            -points_needed,
                            "exchange_p2g",
                            f"تبديل {points_needed} نقطة إلى {gems_wanted} جوهرة",
                            now,
                        )
                        new_gems = self._apply_gems_delta_sync(conn, user_id, gems_wanted)
                        conn.commit()
                        return {
                            "ok": True,
                            "points_spent": points_needed,
                            "gems_out": gems_wanted,
                            "new_points": new_pts,
                            "new_gems": new_gems,
                        }
                    except Exception:
                        conn.rollback()
                        raise
            return await asyncio.to_thread(_run)

    async def exchange_gems_to_points(self, user_id: int, gems_amount: int) -> dict[str, Any]:
        if gems_amount <= 0:
            return {"ok": False, "error": "أدخل عدداً أكبر من 0."}
        rates = await self.get_swap_rates()
        pts_out = gems_amount * rates["g2p_points"]
        now = utc_now_str()
        async with self._lock:
            def _run() -> dict[str, Any]:
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        u = conn.execute("SELECT gems_balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
                        if not u or int(u["gems_balance"]) < gems_amount:
                            conn.rollback()
                            return {"ok": False, "error": "رصيد الجواهر غير كافٍ."}
                        new_gems = self._apply_gems_delta_sync(conn, user_id, -gems_amount)
                        new_pts = self._apply_points_delta_sync(
                            conn,
                            user_id,
                            pts_out,
                            "exchange_g2p",
                            f"تبديل {gems_amount} جوهرة إلى {pts_out} نقطة",
                            now,
                        )
                        conn.commit()
                        return {
                            "ok": True,
                            "gems_spent": gems_amount,
                            "pts_out": pts_out,
                            "new_points": new_pts,
                            "new_gems": new_gems,
                        }
                    except Exception:
                        conn.rollback()
                        raise
            return await asyncio.to_thread(_run)

    async def create_gem_promo_code(self, code: str, gems: int, max_uses: int) -> tuple[bool, str, Optional[dict[str, Any]]]:
        clean_code = code.strip()
        if not clean_code or len(clean_code) > 40 or any(ch.isspace() for ch in clean_code):
            return False, "الكود يجب أن يكون بدون مسافات وطوله بين 1 و40 حرفاً.", None
        if gems <= 0 or max_uses <= 0:
            return False, "عدد الجواهر وعدد الأشخاص يجب أن يكون أكبر من 0.", None
        now = utc_now_str()
        async with self._lock:
            def _run() -> tuple[bool, str, Optional[dict[str, Any]]]:
                with self._connect_sync() as conn:
                    if conn.execute("SELECT id FROM gem_promo_codes WHERE LOWER(code) = LOWER(?)", (clean_code,)).fetchone():
                        return False, f"الكود «{clean_code}» موجود مسبقاً.", None
                    cur = conn.execute(
                        "INSERT INTO gem_promo_codes (code, gems, max_uses, used_count, is_active, created_at) VALUES (?, ?, ?, 0, 1, ?)",
                        (clean_code, gems, max_uses, now),
                    )
                    conn.commit()
                    row = dict(conn.execute("SELECT * FROM gem_promo_codes WHERE id = ?", (cur.lastrowid,)).fetchone())
                    return True, "تم إنشاء كود الجواهر بنجاح.", row
            return await asyncio.to_thread(_run)

    async def get_gem_promo_codes(self) -> list[dict[str, Any]]:
        def _run() -> list[dict[str, Any]]:
            with self._connect_sync() as conn:
                rows = conn.execute("SELECT * FROM gem_promo_codes ORDER BY id DESC").fetchall()
                return [dict(r) for r in rows]
        return await asyncio.to_thread(_run)

    async def delete_gem_promo_code(self, promo_id: int) -> bool:
        async with self._lock:
            def _run() -> bool:
                with self._connect_sync() as conn:
                    cur = conn.execute("DELETE FROM gem_promo_codes WHERE id = ?", (promo_id,))
                    conn.commit()
                    return cur.rowcount > 0
            return await asyncio.to_thread(_run)

    async def redeem_gem_promo_code(self, user_id: int, raw_code: str) -> dict[str, Any]:
        clean_code = raw_code.strip()
        now = utc_now_str()
        async with self._lock:
            def _run() -> dict[str, Any]:
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        promo = conn.execute("SELECT * FROM gem_promo_codes WHERE LOWER(code) = LOWER(?)", (clean_code,)).fetchone()
                        if not promo or int(promo["is_active"]) != 1:
                            conn.rollback()
                            return {"ok": False, "error": "كود الجواهر غير صالح أو منتهي."}
                        if int(promo["used_count"]) >= int(promo["max_uses"]):
                            conn.rollback()
                            return {"ok": False, "error": "تم استنفاد الكود."}
                        if conn.execute("SELECT id FROM gem_promo_code_uses WHERE promo_id = ? AND user_id = ?", (int(promo["id"]), user_id)).fetchone():
                            conn.rollback()
                            return {"ok": False, "error": "لقد استخدمت هذا الكود مسبقاً."}
                        gems = int(promo["gems"])
                        new_used = int(promo["used_count"]) + 1
                        new_act = 1 if new_used < int(promo["max_uses"]) else 0
                        conn.execute("INSERT INTO gem_promo_code_uses (promo_id, user_id, used_at) VALUES (?, ?, ?)", (int(promo["id"]), user_id, now))
                        conn.execute("UPDATE gem_promo_codes SET used_count = ?, is_active = ? WHERE id = ?", (new_used, new_act, int(promo["id"])))
                        new_gems = self._apply_gems_delta_sync(conn, user_id, gems)
                        conn.commit()
                        return {"ok": True, "code": str(promo["code"]), "gems": gems, "new_gems": new_gems}
                    except Exception:
                        conn.rollback()
                        raise
            return await asyncio.to_thread(_run)

    async def spin_wheel(self, user_id: int) -> dict[str, Any]:
        cost_str = await self.get_setting("wheel_spin_cost", "1")
        cost = int(cost_str) if cost_str.isdigit() and int(cost_str) > 0 else 1
        now = utc_now_str()
        async with self._lock:
            def _run() -> dict[str, Any]:
                with self._connect_sync() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        u = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
                        if not u or int(u["balance"]) < cost:
                            conn.rollback()
                            return {"ok": False, "error": f"تحتاج إلى {cost} نقطة للدوران."}
                        self._apply_points_delta_sync(conn, user_id, -cost, "wheel_spin", "لفة عجلة الحظ", now)
                        r = random.uniform(0, 100)
                        if r < 1.5:
                            slot, reward = 1, 100      # قليل جداً
                        elif r < 6.5:
                            slot, reward = 3, 40       # قليل
                        elif r < 16.5:
                            slot, reward = 5, 15       # متوسط
                        elif r < 51.5:
                            slot, reward = 7, 5        # شائع
                        else:
                            slot = random.choice([0, 2, 4, 6])
                            reward = 0                 # الأغلب
                        new_bal = int(conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()["balance"])
                        if reward > 0:
                            new_bal = self._apply_points_delta_sync(conn, user_id, reward, "wheel_win", f"ربح عجلة الحظ (مكان {slot + 1})", now)
                        conn.execute("INSERT INTO wheel_spins (user_id, slot_index, reward_points, created_at) VALUES (?, ?, ?, ?)", (user_id, slot, reward, now))
                        conn.commit()
                        return {"ok": True, "slot": slot + 1, "reward": reward, "cost": cost, "new_balance": new_bal}
                    except Exception:
                        conn.rollback()
                        raise
            return await asyncio.to_thread(_run)

    async def add_review(self, user_id: int, rating: int, comment: str) -> None:
        now = utc_now_str()
        async with self._lock:
            def _run() -> None:
                with self._connect_sync() as conn:
                    conn.execute("INSERT INTO reviews (user_id, rating, comment, created_at) VALUES (?, ?, ?, ?)", (user_id, rating, comment.strip()[:500], now))
                    conn.commit()
            await asyncio.to_thread(_run)

    async def get_stats(self) -> dict[str, int]:
        def _run() -> dict[str, int]:
            with self._connect_sync() as conn:
                users_c = int(conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"])
                refs_c = int(conn.execute("SELECT COUNT(*) AS c FROM referrals WHERE status = 'rewarded'").fetchone()["c"])
                secs_c = int(conn.execute("SELECT COUNT(*) AS c FROM sections").fetchone()["c"])
                prods_c = int(conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"])
                mlist_c = int(conn.execute("SELECT COUNT(*) AS c FROM member_listings WHERE is_active = 1").fetchone()["c"])
                inv_c = int(conn.execute("SELECT COUNT(*) AS c FROM inventory WHERE is_sold = 0").fetchone()["c"])
                comp_row = conn.execute("SELECT COUNT(*) AS c, COALESCE(SUM(price_points), 0) AS s FROM orders WHERE status = 'completed'").fetchone()
                pend_c = int(conn.execute("SELECT COUNT(*) AS c FROM orders WHERE status = 'pending'").fetchone()["c"])
                promos_c = int(conn.execute("SELECT COUNT(*) AS c FROM channel_promotions WHERE is_active = 1").fetchone()["c"])
                return {
                    "users": users_c,
                    "referrals": refs_c,
                    "sections": secs_c,
                    "products": prods_c,
                    "member_listings": mlist_c,
                    "inventory": inv_c,
                    "completed_orders": int(comp_row["c"]),
                    "sales_points": int(comp_row["s"]),
                    "pending_orders": pend_c,
                    "active_promos": promos_c,
                }

        return await asyncio.to_thread(_run)


# ================= التحقق من العضوية ومراقبة مغادرة قنوات التمويل =================
async def _is_member_of_chat(bot: Bot, chat_target: str | int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id=chat_target, user_id=user_id)
        return member.status in {
            ChatMemberStatus.CREATOR,
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.MEMBER,
            ChatMemberStatus.RESTRICTED,
        }
    except Exception:
        return False


async def sync_left_channel_promotions_for_user(bot: Bot, db: Database, user_id: int) -> list[dict[str, Any]]:
    active_claims = await db.get_claimed_active_promotions_for_user(user_id)
    if not active_claims:
        return []

    all_deducted: list[dict[str, Any]] = []
    for cl in active_claims:
        still_in = await _is_member_of_chat(bot, int(cl["chat_id"]), user_id)
        if not still_in:
            items = await db.deduct_left_promotion_by_chat_and_user(int(cl["chat_id"]), user_id)
            all_deducted.extend(items)
    return all_deducted


# ================= النشر التلقائي في القناة المحددة =================
async def publish_new_product_to_channel(bot: Bot, db: Database, prod: dict[str, Any]) -> None:
    feed_ch_id, _ = await db.get_feed_channel()
    if not feed_ch_id:
        return

    try:
        bot_username = (await bot.get_me()).username
        bot_url = f"https://t.me/{bot_username}" if bot_username else None
    except Exception:
        bot_url = None

    is_member_listing = bool(prod.get("is_member_listing")) or prod.get("seller_id") is not None
    if is_member_listing:
        s_id = int(prod["seller_id"])
        s_handle = format_seller_handle(prod.get("seller_username"), s_id)
        s_name = str(prod.get("seller_name") or s_id)
        header = "✨ <b>عرض جديد في سوق الأعضاء</b> ✨"
        clean_method = str(prod.get("payment_method") or "تواصل مع البائع")
        clean_price = str(prod.get("custom_price_text") or "")
        seller_block = f"\n👤 <b>البائع:</b> {s_name} ({s_handle})"
        qty_block = ""
        desc_txt = str(prod.get("description") or "")
    else:
        sec_name = str(prod.get("section_name") or "المتجر")
        header = f"✨ <b>منتج جديد في قسم {sec_name}</b> ✨"
        cur = str(prod.get("currency") or "points")
        clean_method = "جواهر البوت 💎" if cur == "gems" else "نقاط البوت"
        clean_price = format_price_display(int(prod["price_points"]), cur)
        seller_block = ""
        qty_block = f"\n📦 <b>الكمية المتاحة:</b> <b>{format_quantity_label(prod)}</b>"
        desc_txt = (
            "<i>تفاصيل المحتوى مخفية لحين الشراء.</i>"
            if prod.get("visibility") == "hidden_details"
            else str(prod.get("description") or "")
        )

    post_text = (
        f"{header}\n"
        f"──────────────────────────\n"
        f"📦 <b>المنتج / العرض:</b> <b>{prod['name']}</b>\n"
        f"📝 <b>الوصف:</b> {desc_txt}\n"
        f"💳 <b>طريقة الدفع:</b> <b>{clean_method}</b>\n"
        f"💲 <b>السعر:</b> <b>{clean_price}</b>{qty_block}{seller_block}\n"
        f"──────────────────────────"
    )

    kb: Optional[InlineKeyboardMarkup] = None
    if bot_url:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[_btn("🛍️ الدخول إلى البوت والشراء", url=bot_url, style="success")]]
        )

    try:
        if prod.get("photo_file_id"):
            if str(prod.get("media_type") or "photo") == "video":
                await bot.send_video(chat_id=feed_ch_id, video=str(prod["photo_file_id"]), caption=post_text, reply_markup=kb)
            else:
                await bot.send_photo(chat_id=feed_ch_id, photo=str(prod["photo_file_id"]), caption=post_text, reply_markup=kb)
        else:
            await bot.send_message(chat_id=feed_ch_id, text=post_text, reply_markup=kb)
    except Exception as exc:
        logger.warning("Failed to publish new product to feed channel %s: %s", feed_ch_id, exc)


async def publish_purchase_to_channel(
    bot: Bot,
    db: Database,
    *,
    buyer_id: int,
    buyer_username: Optional[str],
    buyer_full_name: str,
    product_name: str,
    price_text: str,
    anonymous: bool = False,
) -> None:
    feed_ch_id, _ = await db.get_feed_channel()
    if not feed_ch_id:
        return

    try:
        bot_username = (await bot.get_me()).username
        bot_url = f"https://t.me/{bot_username}" if bot_username else None
    except Exception:
        bot_url = None

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if anonymous:
        msg_text = (
            "🕵️ <b>إثبات عملية شراء (مشتري مخفي)</b> 💎\n"
            "──────────────────────────\n"
            "👤 <b>المشتري:</b> <i>مخفي (حسب رغبة العضو)</i>\n"
            f"📦 <b>ماذا اشترى:</b> <b>{product_name}</b>\n"
            f"💲 <b>السعر:</b> <b>{price_text}</b>\n"
            f"🕒 <b>الوقت:</b> <code>{now_utc}</code>\n"
            "──────────────────────────\n"
            "✅ <i>تسليم فوري وموثوق داخل المتجر</i>"
        )
    else:
        user_line = format_username_display(buyer_username, "غير متوفر")
        msg_text = (
            "💎 <b>إثبات عملية شراء ناجحة</b> 💎\n"
            "──────────────────────────\n"
            f"🆔 <b>الآيدي:</b> <code>{buyer_id}</code>\n"
            f"🔹 <b>اليوزر:</b> {user_line}\n"
            f"👤 <b>اسم الحساب:</b> <b>{buyer_full_name}</b>\n"
            f"📦 <b>ماذا اشترى:</b> <b>{product_name}</b>\n"
            f"💲 <b>السعر:</b> <b>{price_text}</b>\n"
            f"🕒 <b>الوقت:</b> <code>{now_utc}</code>\n"
            "──────────────────────────\n"
            "✅ <i>تسليم فوري وموثوق داخل المتجر</i>"
        )

    kb: Optional[InlineKeyboardMarkup] = None
    if bot_url:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[_btn("🛍️ تسوّق الآن من البوت", url=bot_url, style="success")]]
        )

    try:
        await bot.send_message(chat_id=feed_ch_id, text=msg_text, reply_markup=kb)
    except Exception as exc:
        logger.warning("Failed to publish purchase log to feed channel %s: %s", feed_ch_id, exc)


# ================= التحقق البشري =================
async def _generate_human_captcha(state: FSMContext, user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    a = random.randint(2, 9)
    b = random.randint(1, 9)
    correct_sum = a + b
    distractor_nums = set()
    while len(distractor_nums) < 5:
        cand = random.randint(3, 18)
        if cand != correct_sum:
            distractor_nums.add(cand)
    num_choices = list(distractor_nums) + [correct_sum]
    random.shuffle(num_choices)

    target_key, target_emoji, target_ar = random.choice(FRUIT_POOL)
    distractor_fruits = random.sample([item for item in FRUIT_POOL if item[0] != target_key], k=5)
    fruit_choices = distractor_fruits + [(target_key, target_emoji, target_ar)]
    random.shuffle(fruit_choices)

    token = uuid.uuid4().hex[:6]
    await state.update_data(
        captcha_token=token,
        captcha_stage=1,
        math_answer=correct_sum,
        fruit_target_key=target_key,
        fruit_target_emoji=target_emoji,
        fruit_target_ar=target_ar,
        fruit_choices=fruit_choices,
    )

    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(0, len(num_choices), 3):
        row = [
            _btn(
                f"🔢 {val}",
                callback_data=f"u_cap_m:{token}:{val}",
                style="primary" if (idx + j) % 2 == 0 else "success",
            )
            for j, val in enumerate(num_choices[idx : idx + 3])
        ]
        rows.append(row)

    text = (
        "🛡️ <b>نظام الحماية والتحقق البشري (1 / 2)</b>\n\n"
        "لمنع الحسابات الوهمية والرشق، يرجى حل العملية البسيطة التالية:\n"
        f"❓ كم يساوي: <b>{a} + {b} = ؟</b>"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _build_fruit_stage_markup(token: str, fruit_choices: list[tuple[str, str, str]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(0, len(fruit_choices), 3):
        row = [
            _btn(
                emoji,
                callback_data=f"u_cap_f:{token}:{key}",
                style="primary" if (idx + j) % 2 == 0 else "success",
            )
            for j, (key, emoji, _) in enumerate(fruit_choices[idx : idx + 3])
        ]
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def check_forced_subscriptions(bot: Bot, db: Database, user_id: int) -> list[dict[str, Any]]:
    if user_id == OWNER_ID:
        return []
    channels = await db.get_forced_channels(active_only=True)
    missing: list[dict[str, Any]] = []
    for ch in channels:
        ok = await _is_member_of_chat(bot, str(ch["chat_target"]), user_id)
        if not ok:
            missing.append(ch)
    return missing


def build_forced_sub_kb(missing_channels: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for ch in missing_channels:
        rows.append([_btn(f"📢 اشترك في: {ch['title']}", url=str(ch["join_url"]), style="primary")])
    rows.append([_btn("✅ تحقق من الاشتراك", callback_data="u_check_fsub", style="success")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ================= الحالات والأزرار =================
class UserStates(StatesGroup):
    human_captcha = State()
    special_code = State()
    redeem_promo = State()
    redeem_gem = State()
    swap_amount = State()
    review_comment = State()
    sell_name = State()
    sell_desc = State()
    sell_photo = State()
    sell_custom_method = State()
    sell_price = State()
    promo_ch_link = State()
    promo_ch_members = State()


class AdminStates(StatesGroup):
    add_sec = State()
    ren_sec = State()
    set_sec_media = State()
    np_name = State()
    np_desc = State()
    np_photo = State()
    np_currency = State()
    np_price = State()
    np_qty_mode = State()
    np_qty_num = State()
    np_handler_username = State()
    np_stock = State()
    edit_prod = State()
    edit_qty_num = State()
    add_stock = State()
    ord_acc = State()
    ord_rej = State()
    set_ref = State()
    set_listing_fee = State()
    set_promo_cost = State()
    set_promo_reward = State()
    set_support = State()
    set_feed_ch = State()
    set_pts_seller = State()
    add_pts_pkg_pts = State()
    add_pts_pkg_price = State()
    edit_pts_pkg_price = State()
    set_p2g_rate = State()
    set_g2p_rate = State()
    set_welcome_media = State()
    set_welcome_text = State()
    promo_points = State()
    promo_users = State()
    promo_code = State()
    gem_promo_gems = State()
    gem_promo_users = State()
    gem_promo_code = State()
    fsub_title = State()
    fsub_target = State()
    fsub_url = State()
    search_uid = State()
    broadcast = State()


async def admin_kb(db: Database) -> InlineKeyboardMarkup:
    enabled = await db.is_store_enabled()
    fee = await db.get_listing_fee()
    p_cost = await db.get_promo_cost_per_member()
    p_rew = await db.get_promo_reward_per_join()
    rates = await db.get_swap_rates()
    feed_ch_id, feed_ch_title = await db.get_feed_channel()
    feed_btn_txt = f"📣 قناة النشر ({feed_ch_title or feed_ch_id})" if feed_ch_id else "📣 قناة النشر (غير محددة)"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _btn("🖼️ صورة/نص الترحيب", callback_data="a_welcome", style="primary"),
            ],
            [
                _btn("➕ إضافة قسم", callback_data="a_sec_add", style="primary"),
                _btn("📂 إدارة الأقسام", callback_data="a_sec_mng", style="success"),
            ],
            [
                _btn("🆕 إضافة منتج", callback_data="a_pr_add", style="success"),
                _btn("✏️ تعديل/حذف المنتجات", callback_data="a_pr_list", style="primary"),
            ],
            [
                _btn("🛒 سوق الأعضاء", callback_data="a_mmkt:0", style="success"),
                _btn("💎 إدارة شراء الجواهر", callback_data="a_pts_mng", style="primary"),
            ],
            [
                _btn(f"🔄 تبديل ({rates['p2g_points']}ن=1💎 | 1💎={rates['g2p_points']}ن)", callback_data="a_swap_rates", style="success"),
            ],
            [
                _btn("📦 إدارة المخزون", callback_data="a_inv", style="primary"),
                _btn("📥 الطلبات المعلقة", callback_data="a_ord_p", style="success"),
            ],
            [
                _btn("🎟️ أكواد النقاط والجواهر", callback_data="a_promo", style="primary"),
                _btn("🔒 الاشتراك الإجباري", callback_data="a_fsub", style="success"),
            ],
            [
                _btn(feed_btn_txt, callback_data="a_feed_ch", style="primary"),
                _btn(f"📢 رسوم النشر ({fee} ن)", callback_data="a_lfee", style="success"),
            ],
            [
                _btn(f"💸 سعر التمويل ({p_cost} ن)", callback_data="a_pcost", style="primary"),
                _btn(f"🎁 مكافأة الانضمام ({p_rew} ن)", callback_data="a_prew", style="success"),
            ],
            [
                _btn("🎁 مكافأة الإحالة", callback_data="a_ref", style="primary"),
                _btn("📞 إدارة الدعم الفني", callback_data="a_sup", style="success"),
            ],
            [
                _btn("👥 المستخدمون", callback_data="a_users:0", style="success"),
                _btn("🔍 بحث ID", callback_data="a_find", style="primary"),
            ],
            [
                _btn("📣 إشعار جماعي", callback_data="a_bcast", style="primary"),
                _btn("📈 الإحصائيات", callback_data="a_stats", style="success"),
            ],
            [
                _btn(
                    "⏸️ تعطيل المتجر" if enabled else "▶️ تفعيل المتجر",
                    callback_data="a_tog_st",
                    style="danger" if enabled else "success",
                ),
                _btn("🏠 واجهة المستخدم", callback_data="u_home", style="primary"),
            ],
        ]
    )


def promo_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("➕ إنشاء كود نقاط", callback_data="a_prm_add", style="success")],
            [_btn("📋 عرض/إدارة أكواد النقاط", callback_data="a_prm_list", style="primary")],
            [_btn("💎 إنشاء كود جواهر", callback_data="a_gprm_add", style="success")],
            [_btn("📋 عرض/إدارة أكواد الجواهر", callback_data="a_gprm_list", style="primary")],
            [admin_home_btn()],
        ]
    )


router = Router()


# ================= مراقبة مغادرة قنوات التمويل لحظياً =================
@router.chat_member()
async def on_chat_member_update(event: ChatMemberUpdated, bot: Bot, db: Database) -> None:
    new_status = event.new_chat_member.status
    old_status = event.old_chat_member.status
    was_in = old_status in {
        ChatMemberStatus.CREATOR,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.RESTRICTED,
    }
    now_out = new_status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}
    target_user = event.new_chat_member.user

    if was_in and now_out and target_user and not target_user.is_bot:
        deducted_list = await db.deduct_left_promotion_by_chat_and_user(int(event.chat.id), int(target_user.id))
        for item in deducted_list:
            try:
                await bot.send_message(
                    int(target_user.id),
                    f"⚠️ <b>تم خصم {item['deducted']} نقاط</b> لأنك غادرت القناة الممولة: <b>{item['title']}</b> قبل مرور {PROMO_LEAVE_PENALTY_DAYS} أيام.\n"
                    f"📺 أُعيدت القناة إلى قائمة <b>قنوات التمويل</b> إذا أردت الانضمام إليها مجدداً.\n"
                    f"💰 رصيدك الحالي: <b>{item['new_balance']}</b> نقطة"
                    + ("\n📌 <i>رصيدك سالب حالياً وسيتم استرجاع المبلغ تلقائياً من أي نقاط تكسبها مستقبلاً.</i>" if item["new_balance"] < 0 else ""),
                )
            except Exception:
                pass


async def _build_home_message(user: dict[str, Any]) -> str:
    return "✨ <b>مرحباً بك في NOVA STORE</b> 👑"


async def _send_welcome_screen(
    target: Message | CallbackQuery,
    db: Database,
    user: dict[str, Any],
    uid: int,
    *,
    edit_if_possible: bool = False,
) -> None:
    welcome_text = (await db.get_setting("welcome_text", "")).strip() or await _build_home_message(user)
    photo_id = (await db.get_setting("welcome_photo_file_id", "")).strip()
    media_type = (await db.get_setting("welcome_media_type", "photo")).strip()
    kb = user_screen_kb(uid)

    bot = target.bot
    chat_id = target.message.chat.id if isinstance(target, CallbackQuery) else target.chat.id

    if photo_id and bot:
        if isinstance(target, CallbackQuery) and edit_if_possible:
            try:
                await target.message.delete()
            except Exception:
                pass
        if media_type == "video":
            await bot.send_video(chat_id=chat_id, video=photo_id, caption=welcome_text, reply_markup=kb)
        else:
            await bot.send_photo(chat_id=chat_id, photo=photo_id, caption=welcome_text, reply_markup=kb)
        return

    if isinstance(target, CallbackQuery) and edit_if_possible:
        try:
            await target.message.edit_text(welcome_text, reply_markup=kb)
            return
        except Exception:
            pass
    await bot.send_message(chat_id=chat_id, text=welcome_text, reply_markup=kb)


def _public_description_only(p: dict[str, Any]) -> str:
    if p.get("visibility") == "hidden_details":
        return "<i>تفاصيل المحتوى مخفية لحين الشراء.</i>"
    return str(p.get("description") or "")


async def _guard_user_gates_message(message: Message, state: FSMContext, db: Database) -> bool:
    if not message.from_user or not message.bot:
        return True
    uid = message.from_user.id
    u = await db.get_user(uid)
    if u and int(u.get("is_verified", 1)) == 0 and uid != OWNER_ID:
        now_ts = time.time()
        cd_until = CAPTCHA_COOLDOWNS.get(uid, 0)
        if now_ts < cd_until:
            wait_sec = int(cd_until - now_ts) + 1
            await message.answer(f"⏳ تم حظرك مؤقتاً لكثرة المحاولات الخاطئة. حاول بعد <b>{wait_sec}</b> ثانية.")
            return False
        await state.set_state(UserStates.human_captcha)
        txt, kb = await _generate_human_captcha(state, uid)
        await message.answer(txt, reply_markup=kb)
        return False

    missing = await check_forced_subscriptions(message.bot, db, uid)
    if not missing:
        return True
    await message.answer(
        "🔒 <b>الاشتراك الإجباري</b>\n"
        "للاستمرار واستخدام البوت، يرجى الاشتراك أولاً في القنوات/المجموعات التالية ثم الضغط على زر التحقق:",
        reply_markup=build_forced_sub_kb(missing),
    )
    return False


async def _guard_user_gates_callback(cb: CallbackQuery, state: FSMContext, db: Database) -> bool:
    if not cb.from_user or not cb.bot:
        return True
    if cb.data and (cb.data.startswith("u_cap_m:") or cb.data.startswith("u_cap_f:")):
        return True

    uid = cb.from_user.id
    u = await db.get_user(uid)
    if u and int(u.get("is_verified", 1)) == 0 and uid != OWNER_ID:
        now_ts = time.time()
        cd_until = CAPTCHA_COOLDOWNS.get(uid, 0)
        if now_ts < cd_until:
            wait_sec = int(cd_until - now_ts) + 1
            await cb.answer(f"حاول بعد {wait_sec} ثانية.", show_alert=True)
            return False
        await state.set_state(UserStates.human_captcha)
        txt, kb = await _generate_human_captcha(state, uid)
        try:
            await cb.message.answer(txt, reply_markup=kb)
        except Exception:
            pass
        await cb.answer("أكمل التحقق البشري أولاً.", show_alert=True)
        return False

    if cb.data == "u_check_fsub":
        return True

    missing = await check_forced_subscriptions(cb.bot, db, uid)
    if not missing:
        return True
    try:
        await cb.message.answer(
            "🔒 <b>الاشتراك الإجباري</b>\n"
            "يرجى الاشتراك أولاً في القنوات/المجموعات المطلوبة ثم الضغط على <b>تحقق من الاشتراك</b>:",
            reply_markup=build_forced_sub_kb(missing),
        )
    except Exception:
        pass
    await cb.answer("يجب الاشتراك في القنوات المطلوبة أولاً.", show_alert=True)
    return False


async def _handle_captcha_failure(cb: CallbackQuery, state: FSMContext) -> None:
    uid = cb.from_user.id
    fails = CAPTCHA_FAILS.get(uid, 0) + 1
    CAPTCHA_FAILS[uid] = fails
    if fails >= 3:
        CAPTCHA_COOLDOWNS[uid] = time.time() + 60
        CAPTCHA_FAILS[uid] = 0
        await cb.answer("⛔ 3 محاولات خاطئة! تم إيقاف التحقق لمدة 60 ثانية.", show_alert=True)
        try:
            await cb.message.edit_text("⛔ <b>تم تجميد التحقق لمدة 60 ثانية بسبب المحاولات المتكررة الخاطئة.</b>")
        except Exception:
            pass
        return

    txt, kb = await _generate_human_captcha(state, uid)
    await cb.answer(f"❌ إجابة خاطئة ({fails}/3)! تم توليد تحقق جديد.", show_alert=True)
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)


@router.callback_query(F.data.startswith("u_cap_m:"))
async def cb_u_cap_m(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user:
        return
    uid = cb.from_user.id
    if time.time() < CAPTCHA_COOLDOWNS.get(uid, 0):
        await cb.answer("⏳ انتظر انتهاء المهلة ثم أعد المحاولة.", show_alert=True)
        return

    parts = cb.data.split(":")
    if len(parts) != 3:
        return
    _, token, val_str = parts
    data = await state.get_data()
    if str(data.get("captcha_token")) != token or int(data.get("captcha_stage", 0)) != 1:
        await cb.answer("انتهت صلاحية هذا التحقق، أعد المحاولة.", show_alert=True)
        return

    if not val_str.isdigit() or int(val_str) != int(data.get("math_answer", -1)):
        await _handle_captcha_failure(cb, state)
        return

    await state.update_data(captcha_stage=2)
    target_emoji = str(data.get("fruit_target_emoji"))
    target_ar = str(data.get("fruit_target_ar"))
    fruit_choices = data.get("fruit_choices") or []
    kb = _build_fruit_stage_markup(token, fruit_choices)
    txt = (
        "🛡️ <b>نظام الحماية والتحقق البشري (2 / 2)</b>\n\n"
        f"✅ أحسنت! الآن اضغط على رمز <b>{target_ar}</b> ({target_emoji}):"
    )
    await cb.answer("✅ المرحلة الأولى صحيحة!")
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)


@router.callback_query(F.data.startswith("u_cap_f:"))
async def cb_u_cap_f(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user:
        return
    uid = cb.from_user.id
    if time.time() < CAPTCHA_COOLDOWNS.get(uid, 0):
        await cb.answer("⏳ انتظر انتهاء المهلة ثم أعد المحاولة.", show_alert=True)
        return

    parts = cb.data.split(":")
    if len(parts) != 3:
        return
    _, token, chosen_key = parts
    data = await state.get_data()
    if str(data.get("captcha_token")) != token or int(data.get("captcha_stage", 0)) != 2:
        await cb.answer("انتهت صلاحية هذا التحقق، أعد المحاولة.", show_alert=True)
        return

    target_key = str(data.get("fruit_target_key") or "")
    if chosen_key != target_key:
        await _handle_captcha_failure(cb, state)
        return

    CAPTCHA_FAILS.pop(uid, None)
    CAPTCHA_COOLDOWNS.pop(uid, None)
    pending_code = data.get("pending_special_code")
    await state.clear()

    reg = await db.mark_user_verified_and_reward_ref(uid)
    user = reg.get("user")
    if not user:
        await cb.answer("تعذر إتمام التحقق.", show_alert=True)
        return

    await cb.answer("✅ تم التحقق البشري بنجاح!")
    try:
        await cb.message.delete()
    except Exception:
        pass

    if reg["referral"]["rewarded"] and cb.bot:
        try:
            await cb.bot.send_message(
                int(reg["referral"]["referrer_id"]),
                f"🎉 انضم صديق حقيقي عبر رابطك وأكمل التحقق البشري: <b>{cb.from_user.full_name}</b>\n💎 حصلت على <b>{reg['referral']['reward_points']}</b> نقطة.",
            )
        except Exception:
            pass

    if cb.bot:
        missing = await check_forced_subscriptions(cb.bot, db, uid)
        if missing:
            await cb.message.answer(
                "🔒 <b>الاشتراك الإجباري</b>\n"
                "للاستمرار واستخدام البوت، يرجى الاشتراك أولاً في القنوات/المجموعات التالية ثم الضغط على زر التحقق:",
                reply_markup=build_forced_sub_kb(missing),
            )
            return

    await _send_welcome_screen(cb, db, user, uid, edit_if_possible=False)

    if pending_code:
        await _send_special_product(cb.message, db, str(pending_code))


@router.message(UserStates.human_captcha)
async def msg_u_human_captcha(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    txt, kb = await _generate_human_captcha(state, message.from_user.id)
    await message.answer("🛡️ يرجى إتمام التحقق البشري عبر الأزرار أدناه أولاً:\n\n" + txt, reply_markup=kb)


@router.callback_query(F.data == "u_check_fsub")
async def cb_u_check_fsub(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not cb.bot:
        return
    if not await _guard_user_gates_callback(cb, state, db):
        return
    missing = await check_forced_subscriptions(cb.bot, db, cb.from_user.id)
    if missing:
        await cb.answer("لم يتم رصد اشتراكك في جميع القنوات بعد!", show_alert=True)
        try:
            await cb.message.edit_reply_markup(reply_markup=build_forced_sub_kb(missing))
        except Exception:
            pass
        return
    u = await db.get_user(cb.from_user.id)
    if not u:
        reg = await db.register_or_update_user(cb.from_user.id, cb.from_user.username, cb.from_user.full_name)
        u = reg["user"]
    await cb.answer("تم التحقق من اشتراكك بنجاح!")
    await _send_welcome_screen(cb, db, u, cb.from_user.id, edit_if_possible=False)


@router.message(CommandStart())
async def on_start(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    if not message.from_user:
        return

    ref_id: Optional[int] = None
    special_code: Optional[str] = None
    parts = (message.text or "").strip().split(maxsplit=1)
    if len(parts) == 2:
        payload = parts[1].strip()
        if payload.startswith("ref_") and payload[4:].isdigit():
            ref_id = int(payload[4:])
        elif payload.upper().startswith("PM-"):
            special_code = payload.upper()

    reg = await db.register_or_update_user(message.from_user.id, message.from_user.username, message.from_user.full_name, ref_id)
    user = reg["user"]
    if int(user["is_banned"]) == 1:
        await message.answer("⛔ حسابك محظور.", reply_markup=ReplyKeyboardRemove())
        return

    if message.bot:
        await sync_left_channel_promotions_for_user(bot=message.bot, db=db, user_id=message.from_user.id)
        user = await db.get_user(message.from_user.id) or user

    if int(user.get("is_verified", 1)) == 0 and message.from_user.id != OWNER_ID:
        await state.set_state(UserStates.human_captcha)
        if special_code:
            await state.update_data(pending_special_code=special_code)
        txt, kb = await _generate_human_captcha(state, message.from_user.id)
        await message.answer(txt, reply_markup=kb)
        return

    if not await _guard_user_gates_message(message, state, db):
        return

    await _send_welcome_screen(message, db, user, message.from_user.id, edit_if_possible=False)

    if special_code:
        await _send_special_product(message, db, special_code)


@router.callback_query(F.data == "u_home")
async def cb_u_home(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    await state.clear()
    if not cb.from_user:
        return
    if cb.bot:
        await sync_left_channel_promotions_for_user(bot=cb.bot, db=db, user_id=cb.from_user.id)
    u = await db.get_user(cb.from_user.id)
    if not u:
        return
    await _send_welcome_screen(cb, db, u, cb.from_user.id, edit_if_possible=True)
    await cb.answer()


# ================= تبديل نقاط <-> جواهر وأكواد الجواهر =================
@router.callback_query(F.data == "u_swap")
async def cb_u_swap(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db) or not cb.from_user:
        return
    u = await db.get_user(cb.from_user.id)
    rates = await db.get_swap_rates()
    txt = (
        "🔄 <b>تبديل النقاط والجواهر</b>\n\n"
        f"💰 نقاطك: <b>{u['balance'] if u else 0}</b> | 💎 جواهرك: <b>{u.get('gems_balance', 0) if u else 0}</b>\n"
        f"• تحويل نقاط إلى جواهر: <b>{rates['p2g_points']}</b> نقطة = <b>1</b> جوهرة\n"
        f"• تحويل جواهر إلى نقاط: <b>1</b> جوهرة = <b>{rates['g2p_points']}</b> نقطة"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("💰 ➡️ 💎 تحويل نقاط إلى جواهر", callback_data="u_swap_p2g", style="primary")],
            [_btn("💎 ➡️ 💰 تحويل جواهر إلى نقاط", callback_data="u_swap_g2p", style="success")],
            [_btn("🎟️ استخدام كود جواهر", callback_data="u_redeem_gem", style="primary")],
            [_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")],
        ]
    )
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data == "u_swap_p2g")
async def cb_u_swap_p2g(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    rates = await db.get_swap_rates()
    await state.update_data(swap_dir="p2g")
    await state.set_state(UserStates.swap_amount)
    await cb.message.answer(
        f"السعر الحالي: <b>{rates['p2g_points']}</b> نقطة = <b>1</b> جوهرة.\n"
        "أرسل عدد <b>الجواهر</b> التي تريد الحصول عليها:",
        reply_markup=user_cancel_home_kb(),
    )
    await cb.answer()


@router.callback_query(F.data == "u_swap_g2p")
async def cb_u_swap_g2p(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    rates = await db.get_swap_rates()
    await state.update_data(swap_dir="g2p")
    await state.set_state(UserStates.swap_amount)
    await cb.message.answer(
        f"السعر الحالي: <b>1</b> جوهرة = <b>{rates['g2p_points']}</b> نقطة.\n"
        "أرسل عدد <b>الجواهر</b> التي تريد تحويلها إلى نقاط:",
        reply_markup=user_cancel_home_kb(),
    )
    await cb.answer()


@router.message(UserStates.swap_amount)
async def msg_u_swap_amount(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user:
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أدخل رقماً أكبر من 0:", reply_markup=user_cancel_home_kb())
        return
    amt = int(raw)
    data = await state.get_data()
    await state.clear()
    if data.get("swap_dir") == "p2g":
        res = await db.exchange_points_to_gems(message.from_user.id, amt)
        if not res.get("ok"):
            await message.answer(f"⚠️ {res.get('error')}", reply_markup=user_screen_kb(message.from_user.id))
            return
        await message.answer(
            f"✅ تم التحويل! تم خصم <b>{res['points_spent']}</b> نقطة وحصلت على <b>{res['gems_out']}</b> جوهرة.\n"
            f"💰 نقاطك: <b>{res['new_points']}</b> | 💎 جواهرك: <b>{res['new_gems']}</b>",
            reply_markup=user_screen_kb(message.from_user.id),
        )
    else:
        res = await db.exchange_gems_to_points(message.from_user.id, amt)
        if not res.get("ok"):
            await message.answer(f"⚠️ {res.get('error')}", reply_markup=user_screen_kb(message.from_user.id))
            return
        await message.answer(
            f"✅ تم التحويل! حصلت على <b>{res['pts_out']}</b> نقطة.\n"
            f"💰 نقاطك: <b>{res['new_points']}</b> | 💎 جواهرك: <b>{res['new_gems']}</b>",
            reply_markup=user_screen_kb(message.from_user.id),
        )


@router.callback_query(F.data == "u_redeem_gem")
async def cb_u_redeem_gem(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(UserStates.redeem_gem)
    await cb.message.answer("🎟️ أرسل كود الجواهر:", reply_markup=user_cancel_home_kb())
    await cb.answer()


@router.message(UserStates.redeem_gem)
async def msg_u_redeem_gem(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user:
        return
    await state.clear()
    res = await db.redeem_gem_promo_code(message.from_user.id, message.text or "")
    if not res.get("ok"):
        await message.answer(f"⚠️ {res.get('error')}", reply_markup=user_screen_kb(message.from_user.id))
        return
    await message.answer(f"✅ تم تفعيل كود الجواهر <code>{res['code']}</code> (+{res['gems']} 💎). رصيدك: <b>{res['new_gems']}</b> 💎", reply_markup=user_screen_kb(message.from_user.id))


# ================= عجلة الحظ (8 أماكن - بدون إظهار النسب) =================
@router.callback_query(F.data == "u_wheel")
async def cb_u_wheel(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    cost = await db.get_setting("wheel_spin_cost", "1")
    txt = (
        "🎡 <b>عجلة الحظ (8 أماكن)</b>\n\n"
        "1️⃣ 0 نقطة | 2️⃣ 100 نقطة\n"
        "3️⃣ 0 نقطة | 4️⃣ 40 نقطة\n"
        "5️⃣ 0 نقطة | 6️⃣ 15 نقطة\n"
        "7️⃣ 0 نقطة | 8️⃣ 5 نقاط\n\n"
        f"🎟️ تكلفة اللفة الواحدة: <b>{cost}</b> نقطة"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn(f"🎡 أدر العجلة ({cost} نقطة)", callback_data="u_wheel_spin", style="success")],
            [_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="primary")],
        ]
    )
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data == "u_wheel_spin")
async def cb_u_wheel_spin(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db) or not cb.from_user:
        return
    res = await db.spin_wheel(cb.from_user.id)
    if not res.get("ok"):
        await cb.answer(res.get("error", "تعذر الدوران."), show_alert=True)
        return
    msg = (
        f"🎡 توقفت العجلة عند المكان <b>#{res['slot']}</b>!\n"
        f"🎁 الربح: <b>+{res['reward']}</b> نقطة\n"
        f"💰 رصيدك الحالي: <b>{res['new_balance']}</b> نقطة"
    )
    await cb.answer(f"🎡 المكان #{res['slot']} — +{res['reward']} نقطة!", show_alert=True)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("🎡 لف مرة أخرى", callback_data="u_wheel_spin", style="success")],
            [_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="primary")],
        ]
    )
    try:
        await cb.message.edit_text(msg, reply_markup=kb)
    except Exception:
        await cb.message.answer(msg, reply_markup=kb)


# ================= تقييم البوت ونشره في قناة النشر =================
@router.callback_query(F.data == "u_review")
async def cb_u_review(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _btn("⭐", callback_data="u_rev_rate:1", style="primary"),
                _btn("⭐⭐", callback_data="u_rev_rate:2", style="primary"),
                _btn("⭐⭐⭐", callback_data="u_rev_rate:3", style="primary"),
                _btn("⭐⭐⭐⭐", callback_data="u_rev_rate:4", style="success"),
                _btn("⭐⭐⭐⭐⭐", callback_data="u_rev_rate:5", style="success"),
            ],
            [_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="danger")],
        ]
    )
    await cb.message.answer("⭐ اختر تقييمك للبوت من 1 إلى 5 نجوم:", reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("u_rev_rate:"))
async def cb_u_rev_rate(cb: CallbackQuery, state: FSMContext) -> None:
    rating = int(cb.data.split(":")[1])
    await state.update_data(rev_rating=rating)
    await state.set_state(UserStates.review_comment)
    await cb.message.answer("✍️ اكتب تعليقك أو رأيك في البوت ليتم نشره في قناة النشر:", reply_markup=user_cancel_home_kb())
    await cb.answer()


@router.message(UserStates.review_comment)
async def msg_u_rev_comment(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user:
        return
    comment = (message.text or "").strip()
    if not comment:
        await message.answer("⚠️ اكتب تعليقاً صالحاً:", reply_markup=user_cancel_home_kb())
        return
    data = await state.get_data()
    rating = int(data.get("rev_rating", 5))
    await state.clear()
    await db.add_review(message.from_user.id, rating, comment)
    feed_ch_id, _ = await db.get_feed_channel()
    if feed_ch_id and message.bot:
        stars = "⭐" * rating
        uname = format_username_display(message.from_user.username, "غير متوفر")
        try:
            await message.bot.send_message(
                feed_ch_id,
                f"🌟 <b>تقييم جديد للبوت</b>\n──────────────────────────\n👤 <b>العضو:</b> {message.from_user.full_name} ({uname})\n🏆 <b>التقييم:</b> {stars} ({rating}/5)\n💬 <b>الرأي:</b> {comment}",
            )
        except Exception:
            pass
    await message.answer("✅ شكراً لتقييمك! تم نشره في قناة النشر.", reply_markup=user_screen_kb(message.from_user.id))


# ================= ميزة شراء الجواهر من البوت =================
@router.callback_query(F.data.in_({"u_buy_gems", "u_buy_pts"}))
async def cb_u_buy_gems(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    seller_user = await db.get_points_seller_username()
    txt = (
        "💎 <b>شراء جواهر من البوت</b>\n\n"
        "اختر وسيلة الدفع المناسبة لك لعرض باقات الجواهر والأسعار المتاحة:\n"
        f"👤 حساب تسليم أكواد الجواهر: <b>{seller_user}</b>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("🟡 1. بينانس (Binance)", callback_data="u_bgems_m:binance", style="primary")],
            [_btn("💳 2. باي بال (PayPal)", callback_data="u_bgems_m:paypal", style="success")],
            [_btn("⭐ 3. نجوم تيليجرام (Telegram Stars)", callback_data="u_bgems_m:stars", style="primary")],
            [_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")],
        ]
    )
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("u_bgems_m:"))
async def cb_u_bgems_m(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    method_key = cb.data.split(":")[1]
    if method_key not in GEMS_PAYMENT_METHODS:
        await cb.answer("طريقة دفع غير صالحة.", show_alert=True)
        return

    packages = await db.get_gems_packages()
    items = packages.get(method_key, [])
    method_label = GEMS_PAYMENT_METHODS[method_key]

    rows: list[list[InlineKeyboardButton]] = []
    if not items:
        txt = f"{method_label}\n\n⚠️ لا توجد باقات جواهر مضافة لهذه الوسيلة حالياً."
    else:
        lines = [f"{method_label}\n\nاختر باقة الجواهر التي تريد شراءها:"]
        for idx, pkg in enumerate(items):
            gems = int(pkg["gems"])
            price = str(pkg["price"])
            lines.append(f"• <b>{gems}</b> جوهرة 💎 ⟵ <b>{price}</b>")
            rows.append([
                _btn(
                    f"💎 {gems} جوهرة — {price}",
                    callback_data=f"u_bgems_req:{method_key}:{idx}",
                    style="primary" if idx % 2 == 0 else "success",
                )
            ])
        txt = "\n".join(lines)

    rows.append([_btn("⬅️ رجوع لوسائل الدفع", callback_data="u_buy_gems", style="primary")])
    rows.append([_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")])
    try:
        await cb.message.edit_text(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        await cb.message.answer(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("u_bgems_req:"))
async def cb_u_bgems_req(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not cb.from_user:
        return
    parts = cb.data.split(":")
    if len(parts) != 3:
        return
    _, method_key, idx_str = parts
    if method_key not in GEMS_PAYMENT_METHODS or not idx_str.isdigit():
        return

    packages = await db.get_gems_packages()
    items = packages.get(method_key, [])
    idx = int(idx_str)
    if idx < 0 or idx >= len(items):
        await cb.answer("الباقة غير متوفرة.", show_alert=True)
        return

    pkg = items[idx]
    gems = int(pkg["gems"])
    price = str(pkg["price"])
    method_label = GEMS_PAYMENT_METHODS[method_key]
    seller_user = await db.get_points_seller_username()
    clean_seller = normalize_telegram_username(seller_user)
    seller_url = f"https://t.me/{clean_seller}" if clean_seller else None

    buyer_id = int(cb.from_user.id)
    buyer_name = str(cb.from_user.full_name or "مستخدم")
    buyer_uname = format_username_display(cb.from_user.username, "غير متوفر")

    if cb.bot:
        try:
            owner_msg = (
                "💎 <b>طلب شراء جواهر جديد!</b>\n"
                "──────────────────────────\n"
                f"👤 <b>الاسم:</b> <b>{buyer_name}</b>\n"
                f"🆔 <b>الآيدي:</b> <code>{buyer_id}</code>\n"
                f"🔹 <b>اليوزر:</b> {buyer_uname}\n"
                f"🏦 <b>وسيلة الدفع:</b> <b>{method_label}</b>\n"
                f"💎 <b>الكمية المطلوبة:</b> <b>{gems}</b> جوهرة\n"
                f"💲 <b>السعر:</b> <b>{price}</b>\n"
                "──────────────────────────\n"
                "🎟️ <i>يمكنك إنشاء كود جواهر وإرساله له بعد تأكيد الدفع.</i>"
            )
            owner_kb = InlineKeyboardMarkup(
                inline_keyboard=[[_btn("💎 إنشاء كود جواهر الآن", callback_data="a_gprm_add", style="success")]]
            )
            await cb.bot.send_message(OWNER_ID, owner_msg, reply_markup=owner_kb)
        except Exception as exc:
            logger.warning("Failed sending gems purchase alert to owner: %s", exc)

    buyer_rows: list[list[InlineKeyboardButton]] = []
    if seller_url:
        buyer_rows.append([_btn(f"📩 تواصل مع المالك ({seller_user})", url=seller_url, style="success")])
    buyer_rows.append([_btn("🎟️ لديّ كود جواهر (تفعيل)", callback_data="u_redeem_gem", style="primary")])
    buyer_rows.append([_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="primary")])

    user_txt = (
        "✅ <b>تم إرسال طلب شراء الجواهر إلى المالك بنجاح!</b>\n\n"
        f"🏦 <b>الوسيلة:</b> {method_label}\n"
        f"💎 <b>الباقة:</b> <b>{gems}</b> جوهرة\n"
        f"💲 <b>السعر:</b> <b>{price}</b>\n\n"
        f"📩 <b>تواصل مع المالك الآن على الحساب:</b> <b>{seller_user}</b>\n"
        "من أجل إتمام الدفع ومنحك <b>كود الجواهر</b> التي تريدها."
    )
    await cb.answer("✅ تم إرسال طلبك للمالك!")
    try:
        await cb.message.edit_text(user_txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=buyer_rows))
    except Exception:
        await cb.message.answer(user_txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=buyer_rows))


# ================= تمويل القنوات وقنوات التمويل =================
@router.callback_query(F.data == "u_promo_add")
async def cb_u_promo_add(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not cb.from_user:
        return
    await db.register_or_update_user(cb.from_user.id, cb.from_user.username, cb.from_user.full_name)
    u = await db.get_user(cb.from_user.id)
    cost_per = await db.get_promo_cost_per_member()
    rew_per = await db.get_promo_reward_per_join()
    bal = int(u["balance"]) if u else 0

    await state.clear()
    await state.set_state(UserStates.promo_ch_link)
    await cb.message.answer(
        f"📣 <b>تمويل قناة بالنقاط</b>\n"
        f"• تكلفة كل عضو: <b>{cost_per}</b> نقطة\n"
        f"• مكافأة المنضم للقناة: <b>{rew_per}</b> نقطة\n"
        f"• رصيدك الحالي: <b>{bal}</b> نقطة\n\n"
        f"⚠️ <i>يجب أن يكون البوت مشرفاً في القناة لكي يتحقق من انضمام الأعضاء ومغادرتهم تلقائياً.</i>\n\n"
        f"1️⃣ <b>أرسل رابط القناة أو <code>@username</code>:</b>",
        reply_markup=user_cancel_home_kb(),
    )
    await cb.answer()


@router.message(UserStates.promo_ch_link)
async def msg_u_promo_ch_link(message: Message, state: FSMContext) -> None:
    if not message.bot:
        return
    api_target, join_url, label = parse_channel_target(message.text or "")
    if not api_target and not join_url:
        await message.answer(
            "⚠️ أرسل رابط قناة صحيح أو <code>@username</code> (مثال: <code>@mychannel</code> أو <code>https://t.me/mychannel</code>):",
            reply_markup=user_cancel_home_kb(),
        )
        return

    if not api_target:
        await message.answer(
            "⚠️ لكي يتمكن البوت من التحقق التلقائي من انضمام الأعضاء، أرسل <code>@username</code> أو رابط قناة عامة:",
            reply_markup=user_cancel_home_kb(),
        )
        return

    try:
        chat_obj = await message.bot.get_chat(api_target)
        me = await message.bot.get_me()
        bot_member = await message.bot.get_chat_member(chat_id=chat_obj.id, user_id=me.id)
        if bot_member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
            await message.answer(
                "⚠️ البوت ليس مشرفاً في هذه القناة بعد! ارفع البوت كمشرف في القناة ثم أرسل الرابط مرة أخرى:",
                reply_markup=user_cancel_home_kb(),
            )
            return
    except Exception:
        await message.answer(
            "⚠️ تعذر الوصول إلى القناة أو التحقق من صلاحيات البوت فيها. تأكد أن البوت مشرف في القناة ثم أعد المحاولة:",
            reply_markup=user_cancel_home_kb(),
        )
        return

    final_url = join_url or (f"https://t.me/{chat_obj.username}" if chat_obj.username else (label or ""))
    if not final_url:
        await message.answer(
            "⚠️ يرجى إرسال رابط دعوة مباشر للقناة (مثل <code>https://t.me/...</code>):",
            reply_markup=user_cancel_home_kb(),
        )
        return

    await state.update_data(
        promo_chat_id=int(chat_obj.id),
        promo_title=str(chat_obj.title or label or "قناة"),
        promo_join_url=final_url,
    )
    await state.set_state(UserStates.promo_ch_members)
    await message.answer(
        f"✅ تم التحقق من القناة: <b>{chat_obj.title or label}</b>\n\n"
        f"2️⃣ <b>أدخل عدد الأعضاء المطلوب تمويلهم</b> (مثلاً: <code>100</code>):",
        reply_markup=user_cancel_home_kb(),
    )


@router.message(UserStates.promo_ch_members)
async def msg_u_promo_ch_members(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user:
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أدخل عدداً صحيحاً للأعضاء أكبر من 0 (مثلاً: <code>100</code>):", reply_markup=user_cancel_home_kb())
        return

    target_members = int(raw)
    data = await state.get_data()
    await db.register_or_update_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
    res = await db.create_channel_promotion(
        owner_user_id=message.from_user.id,
        chat_id=int(data["promo_chat_id"]),
        title=str(data["promo_title"]),
        join_url=str(data["promo_join_url"]),
        target_members=target_members,
    )
    await state.clear()

    if not res.get("ok"):
        await message.answer(
            f"⚠️ {res.get('error', 'تعذر إنشاء التمويل.')}",
            reply_markup=user_screen_kb(message.from_user.id),
        )
        return

    pr = res["promo"]
    await message.answer(
        f"✅ <b>تم إطلاق تمويل القناة بنجاح!</b>\n\n"
        f"📢 القناة: <b>{pr['title']}</b>\n"
        f"👥 العدد المطلوب: <b>{pr['target_members']}</b> عضو\n"
        f"🎁 مكافأة كل منضم: <b>{pr['reward_per_join']}</b> نقطة\n"
        f"💸 المخصوم من رصيدك: <b>{res['total_cost']}</b> نقطة\n"
        f"💰 رصيدك المتبقي: <b>{res['new_balance']}</b> نقطة",
        reply_markup=user_screen_kb(message.from_user.id),
    )


@router.callback_query(F.data.startswith("u_promo_list:"))
async def cb_u_promo_list(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not cb.from_user:
        return
    if cb.bot:
        await sync_left_channel_promotions_for_user(bot=cb.bot, db=db, user_id=cb.from_user.id)

    page = int(cb.data.split(":")[1])
    promos, total = await db.get_available_channel_promotions_for_user(cb.from_user.id, limit=8, offset=page * 8)

    rows: list[list[InlineKeyboardButton]] = []
    if not promos:
        txt = "📺 <b>قنوات التمويل</b>\n\nلا توجد قنوات تمويل جديدة متاحة لك حالياً."
    else:
        lines = [
            f"📺 <b>قنوات التمويل المتاحة</b>\n"
            f"اختر قناة للانضمام والحصول على النقاط (ابقَ فيها {PROMO_LEAVE_PENALTY_DAYS} أيام؛ الخروج قبل ذلك يخصم {PROMO_LEAVE_PENALTY_POINTS} نقاط):"
        ]
        for idx, pr in enumerate(promos):
            rem = int(pr["target_members"]) - int(pr["completed_members"])
            lines.append(
                f"• <b>{pr['title']}</b> | 🎁 <b>+{pr['reward_per_join']}</b> ن | متبقي: <b>{rem}</b> عضو"
            )
            rows.append([
                _btn(
                    f"📺 {pr['title']} (+{pr['reward_per_join']} ن)",
                    callback_data=f"u_promo_view:{pr['id']}",
                    style="primary" if idx % 2 == 0 else "success",
                )
            ])
        txt = "\n".join(lines)

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(_btn("⬅️ السابق", callback_data=f"u_promo_list:{page - 1}", style="primary"))
    if (page + 1) * 8 < total:
        nav.append(_btn("التالي ➡️", callback_data=f"u_promo_list:{page + 1}", style="success"))
    if nav:
        rows.append(nav)
    rows.append([_btn("📣 تمويل قناتي", callback_data="u_promo_add", style="primary")])
    rows.append([_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")])

    try:
        await cb.message.edit_text(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        await cb.message.answer(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("u_promo_view:"))
async def cb_u_promo_view(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    promo_id = int(cb.data.split(":")[1])
    pr = await db.get_channel_promotion(promo_id)
    if not pr or int(pr["is_active"]) != 1 or int(pr["completed_members"]) >= int(pr["target_members"]):
        await cb.answer("هذا التمويل انتهى أو لم يعد متاحاً.", show_alert=True)
        return

    rem = int(pr["target_members"]) - int(pr["completed_members"])
    txt = (
        f"📺 <b>تمويل قناة: {pr['title']}</b>\n\n"
        f"🎁 المكافأة عند الانضمام: <b>+{pr['reward_per_join']}</b> نقطة\n"
        f"👥 المنضمون: <b>{pr['completed_members']} / {pr['target_members']}</b> (متبقي: <b>{rem}</b>)\n"
        f"⚠️ <i>ملاحظة: ابقَ في القناة لمدة {PROMO_LEAVE_PENALTY_DAYS} أيام؛ الخروج قبل مرور {PROMO_LEAVE_PENALTY_DAYS} أيام يخصم منك {PROMO_LEAVE_PENALTY_POINTS} نقاط.</i>\n\n"
        f"1️⃣ اضغط على <b>انضمام للقناة</b>.\n"
        f"2️⃣ ثم اضغط على <b>تحقق واستلم النقاط</b>."
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("📢 انضمام للقناة", url=str(pr["join_url"]), style="primary")],
            [_btn("✅ تحقق واستلم النقاط", callback_data=f"u_promo_claim:{promo_id}", style="success")],
            [_btn("⬅️ رجوع لقنوات التمويل", callback_data="u_promo_list:0", style="primary")],
            [_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")],
        ]
    )
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("u_promo_claim:"))
async def cb_u_promo_claim(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not cb.from_user or not cb.bot:
        return
    promo_id = int(cb.data.split(":")[1])
    pr = await db.get_channel_promotion(promo_id)
    if not pr:
        await cb.answer("التمويل غير موجود.", show_alert=True)
        return

    await db.register_or_update_user(cb.from_user.id, cb.from_user.username, cb.from_user.full_name)
    joined = await _is_member_of_chat(cb.bot, int(pr["chat_id"]), cb.from_user.id)
    if not joined:
        await cb.answer("لم يتم تأكيد انضمامك للقناة بعد! انضم أولاً ثم اضغط تحقق.", show_alert=True)
        return

    res = await db.claim_channel_promotion(promo_id, cb.from_user.id)
    if not res.get("ok"):
        await cb.answer(res.get("error", "تعذر استلام النقاط."), show_alert=True)
        return

    await cb.answer(
        f"✅ تمت إضافة +{res['reward']} نقطة لرصيدك!\n⚠️ ابقَ في القناة {PROMO_LEAVE_PENALTY_DAYS} أيام، وإذا خرجت يُخصم {PROMO_LEAVE_PENALTY_POINTS} نقاط.",
        show_alert=True,
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("📺 قنوات التمويل الجديدة", callback_data="u_promo_list:0", style="primary")],
            [_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")],
        ]
    )
    done_txt = (
        f"✅ <b>تم استلام النقاط بنجاح!</b>\n\n"
        f"📢 القناة: <b>{res['title']}</b>\n"
        f"💎 المكافأة: <b>+{res['reward']}</b> نقطة\n"
        f"💰 رصيدك الحالي: <b>{res['new_balance']}</b> نقطة\n"
        f"⚠️ <i>ابقَ في القناة {PROMO_LEAVE_PENALTY_DAYS} أيام، وإذا خرجت قبل ذلك يُخصم منك {PROMO_LEAVE_PENALTY_POINTS} نقاط.</i>"
    )
    try:
        await cb.message.edit_text(done_txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(done_txt, reply_markup=kb)


# ================= سوق الأعضاء المنفصل =================
@router.callback_query(F.data.startswith("u_mmkt:"))
async def cb_u_mmkt(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not await db.is_store_enabled():
        await cb.answer("🛠️ المتجر متوقف مؤقتاً للصيانة.", show_alert=True)
        return

    page = int(cb.data.split(":")[1])
    items, total = await db.get_member_listings_paginated(limit=10, offset=page * 10)
    rows: list[list[InlineKeyboardButton]] = []
    for idx, it in enumerate(items):
        rows.append([
            _btn(
                f"🏷️ {it['name']} — {it['custom_price_text']}",
                callback_data=f"u_mitem:{it['id']}",
                style="primary" if idx % 2 == 0 else "success",
            )
        ])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(_btn("⬅️ السابق", callback_data=f"u_mmkt:{page - 1}", style="primary"))
    if (page + 1) * 10 < total:
        nav.append(_btn("التالي ➡️", callback_data=f"u_mmkt:{page + 1}", style="success"))
    if nav:
        rows.append(nav)

    rows.append([_btn("📢 عرض شيء للبيع في السوق", callback_data="u_sell_start", style="success")])
    rows.append([_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="primary")])

    txt = (
        f"🛒 <b>سوق الأعضاء ({total})</b>\n"
        f"عروض البيع المباشر بين الأعضاء (منفصلة عن متجر البوت):"
        if items
        else "🛒 <b>سوق الأعضاء</b>\n\nلا توجد عروض من الأعضاء حالياً."
    )
    try:
        await cb.message.edit_text(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        await cb.message.answer(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("u_mitem:"))
async def cb_u_mitem(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    lid = int(cb.data.split(":")[1])
    it = await db.get_member_listing(lid)
    if not it or int(it["is_active"]) != 1:
        await cb.answer("هذا العرض غير متاح حالياً.", show_alert=True)
        return

    s_id = int(it["seller_id"])
    s_handle = format_seller_handle(it.get("seller_username"), s_id)
    s_url = build_seller_contact_url(it.get("seller_username"), s_id)

    btn_rows: list[list[InlineKeyboardButton]] = [
        [_btn("📩 تواصل مع البائع مباشرة", url=s_url, style="success")]
    ]
    if cb.from_user and (cb.from_user.id == s_id or cb.from_user.id == OWNER_ID):
        btn_rows.append([_btn("🗑️ حذف العرض", callback_data=f"u_del_ad:{lid}", style="danger")])
    btn_rows.append([_btn("⬅️ رجوع لسوق الأعضاء", callback_data="u_mmkt:0", style="primary")])
    btn_rows.append([_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")])

    text_body = (
        f"🛒 <b>عرض في سوق الأعضاء</b>\n"
        f"──────────────────────────\n"
        f"🏷️ <b>الشيء:</b> <b>{it['name']}</b>\n"
        f"📝 <b>الوصف:</b> {it['description']}\n"
        f"💳 <b>طريقة البيع:</b> <b>{it['payment_method']}</b>\n"
        f"💲 <b>السعر:</b> <b>{it['custom_price_text']}</b>\n"
        f"👤 <b>البائع:</b> {s_handle} (<code>{s_id}</code>)"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=btn_rows)
    if it.get("photo_file_id") and cb.bot:
        await send_product_media_message(cb.bot, cb.message.chat.id, it, text_body, reply_markup=kb)
    else:
        await cb.message.edit_text(text_body, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data == "u_sell_start")
async def cb_u_sell_start(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not cb.from_user:
        return
    if not await db.is_store_enabled():
        await cb.answer("🛠️ المتجر متوقف مؤقتاً للصيانة.", show_alert=True)
        return

    await db.register_or_update_user(cb.from_user.id, cb.from_user.username, cb.from_user.full_name)
    user = await db.get_user(cb.from_user.id)
    fee = await db.get_listing_fee()
    bal = int(user["balance"]) if user else 0

    if bal < fee:
        await cb.answer(f"تحتاج إلى {fee} نقطة لعرض شيء للبيع (رصيدك: {bal} نقطة).", show_alert=True)
        return

    await state.clear()
    await state.set_state(UserStates.sell_name)
    await cb.message.answer(
        f"📢 <b>عرض شيء للبيع في سوق الأعضاء</b>\n"
        f"💎 رسوم النشر: <b>{fee}</b> نقطة (رصيدك الحالي: <b>{bal}</b> نقطة)\n\n"
        f"1️⃣ <b>أدخل اسم الشيء الذي تريد بيعه:</b>",
        reply_markup=user_cancel_home_kb(),
    )
    await cb.answer()


@router.message(UserStates.sell_name)
async def msg_u_sell_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if len(name) < 2 or len(name) > 100:
        await message.answer("⚠️ أرسل اسماً واضحاً للشيء (من حرفين إلى 100 حرف):", reply_markup=user_cancel_home_kb())
        return
    await state.update_data(sell_name=name)
    await state.set_state(UserStates.sell_desc)
    await message.answer(
        "2️⃣ <b>أبعث وصفاً للشيء الذي تريد بيعه:</b>",
        reply_markup=user_cancel_home_kb(),
    )


@router.message(UserStates.sell_desc)
async def msg_u_sell_desc(message: Message, state: FSMContext) -> None:
    desc = (message.text or "").strip()
    if not desc:
        await message.answer("⚠️ أرسل وصفاً للشيء أولاً:", reply_markup=user_cancel_home_kb())
        return
    await state.update_data(sell_desc=desc)
    await state.set_state(UserStates.sell_photo)
    await message.answer(
        "3️⃣ <b>أرسل صورة أو فيديو الشيء، أو اضغط تخطي:</b>",
        reply_markup=user_skip_or_cancel_kb("u_sell_skip_media"),
    )


@router.callback_query(UserStates.sell_photo, F.data == "u_sell_skip_media")
async def cb_u_sell_skip_media(cb: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(sell_photo=None, sell_media_type="photo")
    await state.set_state(UserStates.sell_price)
    await cb.message.answer(
        "4️⃣ <b>اختر طريقة البيع التي تفضلها:</b>",
        reply_markup=seller_payment_methods_kb(),
    )
    await cb.answer()


@router.message(UserStates.sell_photo)
async def msg_u_sell_photo(message: Message, state: FSMContext) -> None:
    media_id: Optional[str] = None
    media_type = "photo"
    if message.photo:
        media_id = message.photo[-1].file_id
        media_type = "photo"
    elif message.video:
        media_id = message.video.file_id
        media_type = "video"
    else:
        txt = (message.text or "").strip().lower()
        if txt not in {"تخطي", "/skip", "skip"}:
            await message.answer(
                "⚠️ أرسل صورة أو فيديو للشيء، أو اضغط على زر <b>تخطي</b>:",
                reply_markup=user_skip_or_cancel_kb("u_sell_skip_media"),
            )
            return

    await state.update_data(sell_photo=media_id, sell_media_type=media_type)
    await message.answer(
        "4️⃣ <b>اختر طريقة البيع التي تفضلها:</b>",
        reply_markup=seller_payment_methods_kb(),
    )


@router.callback_query(F.data.startswith("u_sell_pm:"))
async def cb_u_sell_pm(cb: CallbackQuery, state: FSMContext) -> None:
    idx = int(cb.data.split(":")[1])
    if idx < 0 or idx >= len(SELLER_PAYMENT_OPTIONS):
        await cb.answer("خيار غير صالح.", show_alert=True)
        return
    method_label = SELLER_PAYMENT_OPTIONS[idx][1]
    await state.update_data(sell_payment_method=method_label)
    await state.set_state(UserStates.sell_price)
    await cb.message.answer(
        f"5️⃣ <b>أدخل سعر البيع كما تحب</b> (طريقة البيع: <b>{method_label}</b>)\n"
        f"مثال: <code>10$</code> أو <code>5000 دج</code> أو <code>2000 فليكسي</code>:",
        reply_markup=user_cancel_home_kb(),
    )
    await cb.answer()


@router.callback_query(F.data == "u_sell_pm_custom")
async def cb_u_sell_pm_custom(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(UserStates.sell_custom_method)
    await cb.message.answer(
        "✍️ <b>اكتب طريقة البيع التي تريدها</b> (مثال: <code>دولار + فليكسي</code> أو <code>تحويل بنكي</code>):",
        reply_markup=user_cancel_home_kb(),
    )
    await cb.answer()


@router.message(UserStates.sell_custom_method)
async def msg_u_sell_custom_method(message: Message, state: FSMContext) -> None:
    method_txt = (message.text or "").strip()
    if len(method_txt) < 2 or len(method_txt) > 80:
        await message.answer("⚠️ اكتب طريقة بيع واضحة (من حرفين إلى 80 حرفاً):", reply_markup=user_cancel_home_kb())
        return
    await state.update_data(sell_payment_method=method_txt)
    await state.set_state(UserStates.sell_price)
    await message.answer(
        f"5️⃣ <b>أدخل سعر البيع كما تحب</b> (طريقة البيع: <b>{method_txt}</b>):",
        reply_markup=user_cancel_home_kb(),
    )


@router.message(UserStates.sell_price)
async def msg_u_sell_price(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user:
        return
    price_txt = (message.text or "").strip()
    if not price_txt or len(price_txt) > 80:
        await message.answer("⚠️ أرسل سعر البيع كما تحب (مثال: <code>15$</code> أو <code>3000 دج</code>):", reply_markup=user_cancel_home_kb())
        return

    data = await state.get_data()
    method_txt = str(data.get("sell_payment_method") or "تواصل مع البائع")
    photo_id = data.get("sell_photo")
    media_type = str(data.get("sell_media_type") or "photo")

    await db.register_or_update_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
    res = await db.publish_member_listing(
        user_id=message.from_user.id,
        name=str(data.get("sell_name", "")),
        description=str(data.get("sell_desc", "")),
        payment_method=method_txt,
        custom_price_text=price_txt,
        photo_file_id=str(photo_id) if photo_id else None,
        media_type=media_type,
    )
    await state.clear()

    if not res.get("ok"):
        await message.answer(
            f"⚠️ {res.get('error', 'تعذر نشر العرض.')}",
            reply_markup=user_screen_kb(message.from_user.id),
        )
        return

    listing = res["listing"]
    if message.bot:
        await publish_new_product_to_channel(message.bot, db, listing)

    seller_handle = format_seller_handle(listing.get("seller_username"), message.from_user.id)
    seller_url = build_seller_contact_url(listing.get("seller_username"), message.from_user.id)

    card_text = (
        f"✨ <b>عرض جديد في سوق الأعضاء</b> ✨\n"
        f"──────────────────────────\n"
        f"🏷️ <b>الشيء:</b> <b>{listing['name']}</b>\n"
        f"📝 <b>الوصف:</b> {listing['description']}\n"
        f"💳 <b>طريقة البيع:</b> <b>{listing['payment_method']}</b>\n"
        f"💲 <b>سعر البيع:</b> <b>{listing['custom_price_text']}</b>\n"
        f"👤 <b>البائع:</b> {seller_handle}\n"
        f"──────────────────────────\n"
        f"📩 للتواصل المباشر مع البائع وإتمام البيع: {seller_handle}"
    )
    card_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("📩 تواصل مع البائع مباشرة", url=seller_url, style="success")],
            [_btn("🗑️ حذف إعلاني", callback_data=f"u_del_ad:{listing['id']}", style="danger")],
            [_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="primary")],
        ]
    )

    if message.bot:
        await send_product_media_message(message.bot, message.chat.id, listing, card_text, reply_markup=card_kb)
    else:
        await message.answer(card_text, reply_markup=card_kb)

    await message.answer(
        f"✅ تم خصم <b>{res['fee']}</b> نقطة ونشر <b>«{listing['name']}»</b> في <b>سوق الأعضاء</b> بنجاح!\n"
        f"💰 رصيدك المتبقي: <b>{res['new_balance']}</b> نقطة.",
        reply_markup=user_screen_kb(message.from_user.id),
    )


@router.callback_query(F.data.startswith("u_del_ad:"))
async def cb_u_del_ad(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not cb.from_user:
        return
    lid = int(cb.data.split(":")[1])
    ok, msg = await db.delete_member_listing(lid, cb.from_user.id)
    if not ok:
        await cb.answer(msg, show_alert=True)
        return
    await cb.answer(msg, show_alert=True)
    try:
        await cb.message.delete()
    except Exception:
        pass
    await cb.message.answer(
        f"✅ {msg}",
        reply_markup=user_screen_kb(cb.from_user.id),
    )


# ================= متجر البوت العادي واختيار الخصوصية عند الشراء =================
async def _send_special_product(message: Message, db: Database, code: str) -> None:
    prod = await db.get_product_by_code(code)
    if not prod or int(prod["is_active"]) != 1:
        await message.answer("⚠️ الرمز الخاص غير صحيح أو غير متاح.")
        return
    qty_txt = format_quantity_label(prod)
    price_txt = format_price_display(int(prod["price_points"]), prod.get("currency"))
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[_btn("🛒 شراء الآن", callback_data=f"ask_buy:sp:{prod['id']}", style="success")]]
    )
    caption = (
        f"🔐 <b>منتج خاص</b> (<code>{prod['special_code']}</code>)\n"
        f"🏷️ <b>{prod['name']}</b>\n"
        f"📝 {prod['description']}\n"
        f"💎 السعر: <b>{price_txt}</b> | 📦 الكمية: <b>{qty_txt}</b>"
    )
    if message.bot:
        await send_product_media_message(message.bot, message.chat.id, prod, caption, reply_markup=kb)
    else:
        await message.answer(caption, reply_markup=kb)


@router.callback_query(F.data == "u_secs")
async def cb_u_secs(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not await db.is_store_enabled():
        await cb.answer("🛠️ المتجر متوقف مؤقتاً للصيانة.", show_alert=True)
        return
    secs = await db.get_sections(active_only=True)
    rows = [
        [
            _btn(
                f"📂 {s['name']}",
                callback_data=f"u_sec:{s['id']}",
                style="primary" if idx % 2 == 0 else "success",
            )
        ]
        for idx, s in enumerate(secs)
    ]
    rows.append([_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")])
    try:
        await cb.message.edit_text("🛍️ <b>أقسام المتجر</b> — اختر قسماً:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        await cb.message.answer("🛍️ <b>أقسام المتجر</b> — اختر قسماً:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("u_sec:"))
async def cb_u_sec(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    sec_id = int(cb.data.split(":")[1])
    sec = await db.get_section(sec_id)
    if not sec or int(sec["is_active"]) != 1:
        await cb.answer("القسم غير متاح.", show_alert=True)
        return
    prods = await db.get_storefront_products(sec_id)
    rows = []
    for idx, p in enumerate(prods):
        price_lbl = format_price_display(int(p["price_points"]), p.get("currency"))
        rows.append([
            _btn(
                f"🏷️ {p['name']} — {price_lbl}",
                callback_data=f"u_pr:{p['id']}",
                style="primary" if idx % 2 == 0 else "success",
            )
        ])
    rows.append([_btn("⬅️ رجوع", callback_data="u_secs", style="primary")])
    rows.append([_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")])
    msg_txt = f"📂 <b>{sec['name']}</b>" if prods else f"📂 <b>{sec['name']}</b>\n\nلا توجد منتجات متاحة حالياً."
    kb = InlineKeyboardMarkup(inline_keyboard=rows)

    sec_media_id = str(sec.get("photo_file_id") or "").strip()
    sec_media_type = str(sec.get("media_type") or "photo").strip()
    if sec_media_id and cb.bot:
        try:
            await cb.message.delete()
        except Exception:
            pass
        if sec_media_type == "video":
            await cb.bot.send_video(chat_id=cb.message.chat.id, video=sec_media_id, caption=msg_txt, reply_markup=kb)
        else:
            await cb.bot.send_photo(chat_id=cb.message.chat.id, photo=sec_media_id, caption=msg_txt, reply_markup=kb)
    else:
        try:
            await cb.message.edit_text(msg_txt, reply_markup=kb)
        except Exception:
            await cb.message.answer(msg_txt, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("u_pr:"))
async def cb_u_pr(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    pid = int(cb.data.split(":")[1])
    p = await db.get_product(pid)
    if not p or int(p["is_active"]) != 1 or p["visibility"] == "completely_hidden":
        await cb.answer("هذا المنتج غير متاح حالياً.", show_alert=True)
        return

    desc = _public_description_only(p)
    qty_label = format_quantity_label(p)
    price_label = format_price_display(int(p["price_points"]), p.get("currency"))
    del_txt = "⚡ تلقائي (يُسلَّم بعد الشراء فقط)" if p["delivery_type"] == "auto" else "🛠️ يدوي"

    btn_rows: list[list[InlineKeyboardButton]] = [
        [_btn("🛒 شراء المنتج", callback_data=f"ask_buy:pub:{pid}", style="success")],
        [_btn("⬅️ رجوع", callback_data=f"u_sec:{p['section_id']}", style="primary")],
        [_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")],
    ]

    text_body = (
        f"🏷️ <b>{p['name']}</b>\n"
        f"📝 {desc}\n"
        f"💲 السعر: <b>{price_label}</b>\n"
        f"📦 الكمية: <b>{qty_label}</b>\n"
        f"🚀 التسليم: {del_txt}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=btn_rows)
    if p.get("photo_file_id") and cb.bot:
        await send_product_media_message(cb.bot, cb.message.chat.id, p, text_body, reply_markup=kb)
    else:
        await cb.message.edit_text(text_body, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("ask_buy:"))
async def cb_ask_buy(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not cb.from_user:
        return
    parts = cb.data.split(":")
    if len(parts) != 3:
        return
    _, mode, pid_str = parts
    pid = int(pid_str)
    p = await db.get_product(pid)
    if not p or int(p["is_active"]) != 1:
        await cb.answer("هذا المنتج غير متاح حالياً.", show_alert=True)
        return

    u = await db.get_user(cb.from_user.id)
    currency = str(p.get("currency") or "points")
    bal = int(u["gems_balance"] or 0) if currency == "gems" else (int(u["balance"]) if u else 0)
    price = int(p["price_points"])
    price_lbl = format_price_display(price, currency)
    if bal < price:
        await cb.answer(f"رصيدك غير كافٍ ({bal} / {price_lbl}).", show_alert=True)
        return

    ask_txt = (
        f"🛍️ <b>تأكيد شراء: {p['name']}</b>\n"
        f"💎 السعر: <b>{price_lbl}</b> (رصيدك: <b>{bal}</b>)\n\n"
        f"📢 <b>كيف تفضل نشر إعلان الشراء في القناة؟</b>\n"
        f"• <b>بشكل عام:</b> يُنشر اسم حسابك والآيدي واليوزر في إثبات الشراء.\n"
        f"• <b>بشكل مخفي:</b> يُنشر إثبات الشراء مع إخفاء جميع معلوماتك تماماً."
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("🌐 شراء بشكل عام (إظهار معلوماتي)", callback_data=f"do_buy:{mode}:{pid}:0", style="success")],
            [_btn("🕵️ شراء بشكل مخفي (إخفاء معلوماتي)", callback_data=f"do_buy:{mode}:{pid}:1", style="primary")],
            [_btn("❌ إلغاء", callback_data="u_home", style="danger")],
        ]
    )
    try:
        await cb.message.edit_text(ask_txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(ask_txt, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("do_buy:"))
async def cb_do_buy(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    parts = cb.data.split(":")
    if len(parts) != 4:
        return
    _, mode, pid_str, anon_flag = parts
    allow_hidden = mode == "sp"
    anonymous = anon_flag == "1"
    await _do_buy(cb, db, int(pid_str), allow_hidden=allow_hidden, anonymous=anonymous)


async def _do_buy(cb: CallbackQuery, db: Database, pid: int, allow_hidden: bool, anonymous: bool = False) -> None:
    if not cb.from_user:
        return
    res = await db.create_purchase(cb.from_user.id, pid, allow_hidden=allow_hidden)
    if not res.get("ok"):
        await cb.answer(res.get("error", "تعذر الشراء."), show_alert=True)
        return

    buyer_id = int(cb.from_user.id)
    buyer_name = str(cb.from_user.full_name or "مستخدم")
    buyer_user_display = format_username_display(cb.from_user.username, "غير متوفر")
    order_uid = str(res["order_uid"])
    prod_name = str(res["product_name"])
    price_pts = int(res["price_points"])
    currency = str(res.get("currency") or "points")
    price_str = format_price_display(price_pts, currency)
    bal_after_str = f"{res['new_gems']} 💎" if currency == "gems" else f"{res['new_balance']} نقطة"

    if cb.bot:
        await publish_purchase_to_channel(
            cb.bot,
            db,
            buyer_id=buyer_id,
            buyer_username=cb.from_user.username,
            buyer_full_name=buyer_name,
            product_name=prod_name,
            price_text=price_str,
            anonymous=anonymous,
        )

    await cb.answer("تمت عملية الشراء بنجاح!")
    back_kb = InlineKeyboardMarkup(inline_keyboard=[[_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")]])
    qty_info = (
        "الكمية: <b>لانهائية (∞)</b>"
        if res.get("is_unlimited_qty")
        else f"الكمية المتبقية: <b>{res.get('remaining_qty', 0)}</b>"
    )
    privacy_note = "🕵️ <i>تم نشر إثبات الشراء في القناة مع إخفاء معلوماتك.</i>" if anonymous else "🌐 <i>تم نشر إثبات الشراء في القناة بشكل عام.</i>"

    if res["delivery_type"] == "auto":
        header_html = (
            f"✅ <b>تم الشراء واستلام المحتوى بنجاح!</b>\n\n"
            f"🧾 الطلب: <code>{order_uid}</code>\n"
            f"🏷️ المنتج: <b>{prod_name}</b>\n"
            f"📦 {qty_info}\n"
            f"💎 المخصوم: <b>{price_str}</b> | الرصيد: <b>{bal_after_str}</b>\n"
            f"{privacy_note}"
        )
        raw_del = str(res["delivery_content"] or "")
        media_items, _ = _extract_media_items(raw_del)
        if media_items and cb.bot:
            try:
                await cb.message.delete()
            except Exception:
                pass
            await send_delivery_to_chat(cb.bot, buyer_id, header_html, raw_del, reply_markup=back_kb)
        else:
            done_txt = f"{header_html}\n\n🎁 <b>محتوى التسليم:</b>\n<pre>{raw_del}</pre>"
            try:
                await cb.message.edit_text(done_txt, reply_markup=back_kb)
            except Exception:
                await cb.message.answer(done_txt, reply_markup=back_kb)

        if cb.bot:
            try:
                owner_auto_msg = (
                    f"🛒 <b>إشعار شراء جديد (تسليم تلقائي)</b>\n"
                    f"──────────────────────────\n"
                    f"👤 <b>اسم المشتري:</b> <b>{buyer_name}</b>\n"
                    f"🆔 <b>آيدي المشتري:</b> <code>{buyer_id}</code>\n"
                    f"🔹 <b>يوزر المشتري:</b> {buyer_user_display}\n"
                    f"🏷️ <b>المنتج:</b> <b>{prod_name}</b>\n"
                    f"💎 <b>السعر:</b> <b>{price_str}</b>\n"
                    f"🧾 <b>رقم الطلب:</b> <code>{order_uid}</code> (#{res['order_id']})\n"
                    f"📢 <b>وضع الإعلان:</b> {'مخفي 🕵️' if anonymous else 'عام 🌐'}\n"
                    f"⚡ <b>نوع التسليم:</b> تلقائي (تم التسليم)"
                )
                await cb.bot.send_message(OWNER_ID, owner_auto_msg)
            except Exception:
                pass
    else:
        raw_handler = normalize_telegram_username(res.get("delivery_handler_username"))
        support_fallback = normalize_telegram_username(await db.get_setting("support_contact", DEFAULT_SUPPORT_CONTACT))
        target_handler = raw_handler or support_fallback
        handler_display = f"@{target_handler}" if target_handler else "الدعم الفني"
        handler_url = f"https://t.me/{target_handler}" if target_handler else None

        buyer_rows: list[list[InlineKeyboardButton]] = []
        if handler_url:
            buyer_rows.append([_btn(f"📩 تواصل مع المُسلِّم ({handler_display})", url=handler_url, style="success")])
        buyer_rows.append([_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="primary")])
        buyer_manual_kb = InlineKeyboardMarkup(inline_keyboard=buyer_rows)

        pend_txt = (
            f"✅ <b>تم إتمام الشراء وخصم الرصيد بنجاح!</b>\n\n"
            f"🧾 رقم الطلب: <code>{order_uid}</code>\n"
            f"🏷️ المنتج: <b>{prod_name}</b>\n"
            f"💎 المخصوم: <b>{price_str}</b> | رصيدك الحالي: <b>{bal_after_str}</b>\n"
            f"📦 {qty_info}\n"
            f"{privacy_note}\n\n"
            f"🛠️ <b>التسليم يدوي:</b>\n"
            f"يرجى التواصل مع حساب المُسلِّم المخصص: <b>{handler_display}</b> من أجل استلام الحساب/المنتج وتأكيد التفاصيل."
        )
        try:
            await cb.message.edit_text(pend_txt, reply_markup=buyer_manual_kb)
        except Exception:
            await cb.message.answer(pend_txt, reply_markup=buyer_manual_kb)

        if cb.bot:
            try:
                owner_kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            _btn("✅ قبول الطلب", callback_data=f"a_o_acc:{res['order_id']}", style="success"),
                            _btn("❌ رفض وإرجاع", callback_data=f"a_o_rej:{res['order_id']}", style="danger"),
                        ]
                    ]
                )
                owner_manual_msg = (
                    f"📥 <b>إشعار شراء منتج يدوي</b>\n"
                    f"──────────────────────────\n"
                    f"👤 <b>اسم المشتري:</b> <b>{buyer_name}</b>\n"
                    f"🆔 <b>آيدي المشتري:</b> <code>{buyer_id}</code>\n"
                    f"🔹 <b>يوزر المشتري:</b> {buyer_user_display}\n"
                    f"🏷️ <b>اسم المنتج:</b> <b>{prod_name}</b>\n"
                    f"💎 <b>السعر:</b> <b>{price_str}</b>\n"
                    f"🧾 <b>رقم الطلب:</b> <code>{order_uid}</code> (#{res['order_id']})\n"
                    f"📢 <b>وضع الإعلان:</b> {'مخفي 🕵️' if anonymous else 'عام 🌐'}\n"
                    f"🛠️ <b>المُسلِّم المخصص:</b> <b>{handler_display}</b>\n"
                    f"⏳ <b>الحالة:</b> قيد المتابعة والتسليم"
                )
                await cb.bot.send_message(OWNER_ID, owner_manual_msg, reply_markup=owner_kb)
            except Exception:
                pass


@router.callback_query(F.data == "u_wallet")
async def cb_u_wallet(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not cb.from_user:
        return
    if cb.bot:
        await sync_left_channel_promotions_for_user(bot=cb.bot, db=db, user_id=cb.from_user.id)
    u = await db.get_user(cb.from_user.id)
    if not u:
        return
    txs = await db.get_user_transactions(cb.from_user.id, limit=10)
    tx_txt = "\n".join(
        f"• <b>{'+' if int(t['amount']) > 0 else ''}{t['amount']}</b> ن (الرصيد: {t['balance_after']}) — {t['reason']} <i>[{t['created_at']}]</i>"
        for t in txs
    ) or "<i>لا توجد معاملات بعد.</i>"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("🔄 تبديل نقاط/جواهر", callback_data="u_swap", style="primary")],
            [_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")],
        ]
    )
    bal = int(u["balance"])
    gems = int(u.get("gems_balance", 0))
    debt_line = "\n⚠️ <i>لديك رصيد سالب؛ سيتم تعويضه تلقائياً من أي نقاط جديدة تكسبها.</i>" if bal < 0 else ""
    txt = (
        f"💰 <b>محفظتي</b>\n\n"
        f"💎 النقاط الحالية: <b>{bal}</b> نقطة | 💎 الجواهر: <b>{gems}</b> جوهرة{debt_line}\n"
        f"📈 المكتسبة: <b>{u['earned_points']}</b> | 📉 المصروفة: <b>{u['spent_points']}</b>\n\n"
        f"📜 <b>سجل المعاملات:</b>\n{tx_txt}"
    )
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data == "u_earn")
async def cb_u_earn(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not cb.from_user or not cb.bot:
        return
    rew = await db.get_referral_reward()
    p_rew = await db.get_promo_reward_per_join()
    link = await create_start_link(cb.bot, f"ref_{cb.from_user.id}", encode=False)
    txt = (
        f"🎁 <b>جمع النقاط</b>\n\n"
        f"1️⃣ <b>دعوة الأصدقاء:</b> احصل على <b>{rew}</b> نقطة لكل صديق جديد:\n<code>{link}</code>\n\n"
        f"2️⃣ <b>قنوات التمويل:</b> انضم للقنوات الممولة واحصل على <b>+{p_rew}</b> نقطة لكل قناة.\n\n"
        f"3️⃣ <b>أكواد النقاط:</b> استخدم كود نقاط صالح للحصول على نقاط إضافية.\n\n"
        f"4️⃣ <b>شراء جواهر:</b> اشترِ الجواهر مباشرة عبر بينانس أو باي بال أو نجوم تيليجرام."
    )
    kb = build_earn_points_kb()
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data == "u_redeem_promo")
async def cb_u_redeem_promo(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    await state.set_state(UserStates.redeem_promo)
    await cb.message.answer("🎟️ أرسل كود النقاط الذي حصلت عليه:", reply_markup=user_cancel_home_kb())
    await cb.answer()


@router.message(UserStates.redeem_promo)
async def msg_u_redeem_promo(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user:
        return
    await state.clear()
    res = await db.redeem_promo_code(message.from_user.id, message.text or "")
    if not res.get("ok"):
        await message.answer(f"⚠️ {res.get('error', 'تعذر استخدام الكود.')}", reply_markup=user_screen_kb(message.from_user.id))
        return
    await message.answer(
        f"✅ تم تفعيل الكود <code>{res['code']}</code> بنجاح!\n"
        f"💎 حصلت على: <b>+{res['points']}</b> نقطة\n"
        f"💰 رصيدك الحالي: <b>{res['new_balance']}</b> نقطة",
        reply_markup=user_screen_kb(message.from_user.id),
    )


@router.callback_query(F.data == "u_ref")
async def cb_u_ref(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not cb.from_user or not cb.bot:
        return
    rew = await db.get_referral_reward()
    cnt = await db.get_user_referral_count(cb.from_user.id)
    link = await create_start_link(cb.bot, f"ref_{cb.from_user.id}", encode=False)
    kb = InlineKeyboardMarkup(inline_keyboard=[[_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")]])
    txt = (
        f"👥 <b>دعوة الأصدقاء</b>\n\n"
        f"🔗 رابطك:\n<code>{link}</code>\n"
        f"🎁 المكافأة: <b>{rew}</b> نقطة لكل صديق حقيقي يجتاز التحقق | ✅ إحالاتك: <b>{cnt}</b>"
    )
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data == "u_orders")
async def cb_u_orders(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not cb.from_user:
        return
    ords = await db.get_user_orders(cb.from_user.id)
    kb = InlineKeyboardMarkup(inline_keyboard=[[_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")]])
    if not ords:
        txt = "📦 لا توجد طلبات حتى الآن."
    else:
        st_map = {"pending": "⏳ معلق", "completed": "✅ مكتمل", "rejected": "❌ مرفوض"}
        blocks = []
        for o in ords:
            extra = ""
            if o.get("delivery_type") == "manual" and o.get("delivery_handler_username"):
                extra += f"\n  🛠️ المُسلِّم: <b>@{o['delivery_handler_username']}</b>"
            if o["status"] == "completed" and o["delivery_content"]:
                extra += f"\n  🎁 التسليم:\n{format_delivery_preview_for_orders(str(o['delivery_content']))}"
            price_lbl = format_price_display(int(o["price_points"]), o.get("currency"))
            blocks.append(f"🧾 <code>{o['order_uid']}</code> | <b>{o['product_name']}</b> | {price_lbl} | {st_map.get(o['status'], o['status'])}{extra}")
        txt = "📦 <b>طلباتي ومشترياتي</b>\n\n" + "\n\n".join(blocks)
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data == "u_stats")
async def cb_u_stats(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    if not cb.from_user:
        return
    if cb.bot:
        await sync_left_channel_promotions_for_user(bot=cb.bot, db=db, user_id=cb.from_user.id)
    u = await db.get_user(cb.from_user.id)
    if not u:
        return
    refs = await db.get_user_referral_count(cb.from_user.id)
    kb = InlineKeyboardMarkup(inline_keyboard=[[_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")]])
    gems = int(u.get("gems_balance", 0))
    txt = (
        f"📊 <b>إحصائياتي</b>\n\n"
        f"👤 الاسم: <b>{u['full_name']}</b>\n"
        f"💰 رصيدك الحالي: <b>{u['balance']}</b> نقطة\n"
        f"💎 رصيد الجواهر: <b>{gems}</b> جوهرة\n"
        f"📈 المكتسبة: <b>{u['earned_points']}</b> | 📉 المصروفة: <b>{u['spent_points']}</b>\n"
        f"👥 الإحالات الناجحة: <b>{refs}</b>"
    )
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data == "u_support")
async def cb_u_support(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not await _guard_user_gates_callback(cb, state, db):
        return
    sup = await db.get_setting("support_contact", DEFAULT_SUPPORT_CONTACT)
    kb = InlineKeyboardMarkup(inline_keyboard=[[_btn("🏠 القائمة الرئيسية", callback_data="u_home", style="success")]])
    txt = f"📞 <b>الدعم الفني</b>\nتواصل مع المسؤول الحالي للدعم: <b>{sup}</b>"
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)
    await cb.answer()


# ================= لوحة تحكم المالك =================
def _is_owner(uid: Optional[int]) -> bool:
    return uid == OWNER_ID


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    await state.clear()
    await message.answer("⚙️ <b>لوحة تحكم المالك — POINT MARKET</b>", reply_markup=await admin_kb(db))


@router.callback_query(F.data == "a_back")
async def cb_a_back(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.clear()
    try:
        await cb.message.edit_text("⚙️ <b>لوحة تحكم المالك — POINT MARKET</b>", reply_markup=await admin_kb(db))
    except Exception:
        await cb.message.answer("⚙️ <b>لوحة تحكم المالك — POINT MARKET</b>", reply_markup=await admin_kb(db))
    await cb.answer()


# ================= إدارة صورة ونص الترحيب للمالك =================
async def _render_welcome_menu(cb: CallbackQuery, db: Database) -> None:
    photo_id = (await db.get_setting("welcome_photo_file_id", "")).strip()
    media_type = (await db.get_setting("welcome_media_type", "photo")).strip()
    w_text = (await db.get_setting("welcome_text", "")).strip() or "✨ <b>مرحباً بك في NOVA STORE</b> 👑"
    status_media = f"🟢 مفعّلة ({media_type})" if photo_id else "🔴 غير محددة (نص فقط)"
    txt = (
        "🖼️ <b>إدارة صورة ونص الترحيب</b>\n\n"
        f"• الوسائط: <b>{status_media}</b>\n"
        f"• النص الحالي: {w_text}"
    )
    rows = [
        [_btn("📤 تعيين/تغيير صورة أو فيديو الترحيب", callback_data="a_w_media", style="success")],
        [_btn("✏️ تعديل نص الترحيب", callback_data="a_w_text", style="primary")],
    ]
    if photo_id:
        rows.append([_btn("🗑️ إزالة صورة الترحيب", callback_data="a_w_del_media", style="danger")])
    rows.append([admin_home_btn()])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)


@router.callback_query(F.data == "a_welcome")
async def cb_a_welcome(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.clear()
    await _render_welcome_menu(cb, db)
    await cb.answer()


@router.callback_query(F.data == "a_w_media")
async def cb_a_w_media(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.set_state(AdminStates.set_welcome_media)
    await cb.message.answer("📤 أرسل <b>صورة</b> أو <b>فيديو</b> لواجهة الترحيب:", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.set_welcome_media)
async def msg_a_w_media(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    if message.photo:
        await db.set_setting("welcome_photo_file_id", message.photo[-1].file_id)
        await db.set_setting("welcome_media_type", "photo")
    elif message.video:
        await db.set_setting("welcome_photo_file_id", message.video.file_id)
        await db.set_setting("welcome_media_type", "video")
    else:
        await message.answer("⚠️ أرسل صورة أو فيديو صالحاً:", reply_markup=admin_cancel_home_kb())
        return
    await state.clear()
    await message.answer("✅ تم حفظ صورة/فيديو الترحيب بنجاح.", reply_markup=await admin_kb(db))


@router.callback_query(F.data == "a_w_del_media")
async def cb_a_w_del_media(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await db.set_setting("welcome_photo_file_id", "")
    await cb.answer("تمت إزالة صورة الترحيب.", show_alert=True)
    await _render_welcome_menu(cb, db)


@router.callback_query(F.data == "a_w_text")
async def cb_a_w_text(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.set_state(AdminStates.set_welcome_text)
    await cb.message.answer("✏️ أرسل النص الترحيبي الجديد (يدعم HTML):", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.set_welcome_text)
async def msg_a_w_text(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    txt = (message.text or "").strip()
    if not txt:
        await message.answer("⚠️ أرسل نصاً غير فارغ:", reply_markup=admin_cancel_home_kb())
        return
    await db.set_setting("welcome_text", txt[:1000])
    await state.clear()
    await message.answer("✅ تم تحديث نص الترحيب بنجاح.", reply_markup=await admin_kb(db))


# ================= إدارة أسعار تبديل النقاط والجواهر للمالك =================
async def _render_swap_rates_menu(cb: CallbackQuery, db: Database) -> None:
    rates = await db.get_swap_rates()
    txt = (
        "🔄 <b>إدارة أسعار تبديل النقاط والجواهر</b>\n\n"
        f"• <b>نقاط ⬅️ جواهر:</b> <b>{rates['p2g_points']}</b> نقطة = <b>1</b> جوهرة\n"
        f"• <b>جواهر ⬅️ نقاط:</b> <b>1</b> جوهرة = <b>{rates['g2p_points']}</b> نقطة\n\n"
        "اختر السعر الذي تريد تعديله:"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("✏️ تعديل (نقاط مقابل 1 جوهرة)", callback_data="a_set_p2g", style="primary")],
            [_btn("✏️ تعديل (1 جوهرة مقابل نقاط)", callback_data="a_set_g2p", style="success")],
            [admin_home_btn()],
        ]
    )
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)


@router.callback_query(F.data == "a_swap_rates")
async def cb_a_swap_rates(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.clear()
    await _render_swap_rates_menu(cb, db)
    await cb.answer()


@router.callback_query(F.data == "a_set_p2g")
async def cb_a_set_p2g(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    rates = await db.get_swap_rates()
    await state.set_state(AdminStates.set_p2g_rate)
    await cb.message.answer(
        f"السعر الحالي: <b>{rates['p2g_points']}</b> نقطة = <b>1</b> جوهرة.\n"
        "أرسل عدد <b>النقاط</b> المطلوبة مقابل <b>1 جوهرة</b> (مثال: <code>3</code>):",
        reply_markup=admin_cancel_home_kb(),
    )
    await cb.answer()


@router.message(AdminStates.set_p2g_rate)
async def msg_a_set_p2g(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أدخل رقماً صحيحاً أكبر من 0:", reply_markup=admin_cancel_home_kb())
        return
    val = int(raw)
    await db.set_setting("p2g_points_per_gem", str(val))
    await state.clear()
    await message.answer(f"✅ تم التحديث: <b>{val}</b> نقطة = <b>1</b> جوهرة.", reply_markup=await admin_kb(db))


@router.callback_query(F.data == "a_set_g2p")
async def cb_a_set_g2p(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    rates = await db.get_swap_rates()
    await state.set_state(AdminStates.set_g2p_rate)
    await cb.message.answer(
        f"السعر الحالي: <b>1</b> جوهرة = <b>{rates['g2p_points']}</b> نقطة.\n"
        "أرسل عدد <b>النقاط</b> الناتجة عن <b>1 جوهرة</b> (مثال: <code>2</code>):",
        reply_markup=admin_cancel_home_kb(),
    )
    await cb.answer()


@router.message(AdminStates.set_g2p_rate)
async def msg_a_set_g2p(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أدخل رقماً صحيحاً أكبر من 0:", reply_markup=admin_cancel_home_kb())
        return
    val = int(raw)
    await db.set_setting("g2p_points_per_gem", str(val))
    await state.clear()
    await message.answer(f"✅ تم التحديث: <b>1</b> جوهرة = <b>{val}</b> نقطة.", reply_markup=await admin_kb(db))


# ================= إدارة سوق الأعضاء للمالك =================
@router.callback_query(F.data.startswith("a_mmkt:"))
async def cb_a_mmkt(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.clear()
    page = int(cb.data.split(":")[1])
    items, total = await db.get_member_listings_paginated(limit=10, offset=page * 10)
    rows: list[list[InlineKeyboardButton]] = []
    for idx, it in enumerate(items):
        s_uname = format_username_display(it.get("seller_username"), str(it["seller_id"]))
        rows.append([
            _btn(
                f"🏷️ {it['name']} ({it['custom_price_text']} | {s_uname})",
                callback_data=f"a_mitem:{it['id']}",
                style="primary" if idx % 2 == 0 else "success",
            )
        ])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(_btn("⬅️ السابق", callback_data=f"a_mmkt:{page - 1}", style="primary"))
    if (page + 1) * 10 < total:
        nav.append(_btn("التالي ➡️", callback_data=f"a_mmkt:{page + 1}", style="success"))
    if nav:
        rows.append(nav)
    rows.append([admin_home_btn()])

    txt = (
        f"🛒 <b>إدارة سوق الأعضاء ({total})</b>\n"
        f"اختر أي عرض لمعاينة تفاصيله أو حذفه نهائياً:"
        if items
        else "🛒 <b>إدارة سوق الأعضاء</b>\n\nلا توجد عروض أعضاء حالياً."
    )
    try:
        await cb.message.edit_text(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        await cb.message.answer(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("a_mitem:"))
async def cb_a_mitem(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    lid = int(cb.data.split(":")[1])
    it = await db.get_member_listing(lid)
    if not it:
        await cb.answer("العرض غير موجود.", show_alert=True)
        return
    s_id = int(it["seller_id"])
    s_handle = format_seller_handle(it.get("seller_username"), s_id)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("🗑️ حذف هذا العرض نهائياً", callback_data=f"a_mdel:{lid}", style="danger")],
            [_btn("⬅️ رجوع لسوق الأعضاء", callback_data="a_mmkt:0", style="primary")],
            [admin_home_btn()],
        ]
    )
    txt = (
        f"🛒 <b>تفاصيل عرض العضو #{lid}</b>\n"
        f"──────────────────────────\n"
        f"🏷️ <b>الشيء:</b> <b>{it['name']}</b>\n"
        f"📝 <b>الوصف:</b> {it['description']}\n"
        f"💳 <b>طريقة البيع:</b> <b>{it['payment_method']}</b>\n"
        f"💲 <b>السعر:</b> <b>{it['custom_price_text']}</b>\n"
        f"👤 <b>البائع:</b> {it['seller_name']} ({s_handle} / <code>{s_id}</code>)\n"
        f"🕒 <b>تاريخ النشر:</b> <code>{it['created_at']}</code>"
    )
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("a_mdel:"))
async def cb_a_mdel(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    lid = int(cb.data.split(":")[1])
    ok, msg = await db.delete_member_listing(lid, OWNER_ID)
    await cb.answer(msg, show_alert=True)
    if ok:
        await cb_a_mmkt(cb, state, db)


# ================= إدارة شراء الجواهر للمالك =================
async def _render_admin_gems_menu(cb: CallbackQuery, db: Database) -> None:
    seller_user = await db.get_points_seller_username()
    txt = (
        "💎 <b>إدارة شراء الجواهر من البوت</b>\n\n"
        f"👤 <b>يوزر المسؤول عن تسليم الأكواد:</b> <b>{seller_user}</b>\n\n"
        "اختر وسيلة الدفع لإدارة باقاتها وأسعارها (يمكنك إضافة/تعديل/حذف أي باقة)، أو غيّر اليوزر:"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn(f"👤 تغيير اليوزر ({seller_user})", callback_data="a_pts_seller", style="success")],
            [_btn("🟡 1. أسعار بينانس (Binance)", callback_data="a_pts_m:binance", style="primary")],
            [_btn("💳 2. أسعار باي بال (PayPal)", callback_data="a_pts_m:paypal", style="primary")],
            [_btn("⭐ 3. أسعار نجوم تيليجرام", callback_data="a_pts_m:stars", style="primary")],
            [admin_home_btn()],
        ]
    )
    try:
        await cb.message.edit_text(txt, reply_markup=kb)
    except Exception:
        await cb.message.answer(txt, reply_markup=kb)


@router.callback_query(F.data == "a_pts_mng")
async def cb_a_pts_mng(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.clear()
    await _render_admin_gems_menu(cb, db)
    await cb.answer()


@router.callback_query(F.data == "a_pts_seller")
async def cb_a_pts_seller(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    cur = await db.get_points_seller_username()
    await state.set_state(AdminStates.set_pts_seller)
    await cb.message.answer(
        f"👤 اليوزر الحالي لبيع الجواهر: <b>{cur}</b>\n\n"
        f"أرسل اليوزر الجديد الذي سيتواصل معه المشترون (مثال: <code>@username</code>):",
        reply_markup=admin_cancel_home_kb(),
    )
    await cb.answer()


@router.message(AdminStates.set_pts_seller)
async def msg_a_pts_seller(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    clean = normalize_telegram_username(message.text)
    if not clean:
        await message.answer("⚠️ أدخل يوزر تيليجرام صحيحاً (مثال: <code>@username</code>):", reply_markup=admin_cancel_home_kb())
        return
    await db.set_setting("points_seller_username", f"@{clean}")
    await state.clear()
    await message.answer(
        f"✅ تم تحديث يوزر مسؤول شراء الجواهر إلى: <b>@{clean}</b>",
        reply_markup=await admin_kb(db),
    )


async def _render_admin_gems_method_packages(cb: CallbackQuery, db: Database, method_key: str) -> None:
    packages = await db.get_gems_packages()
    items = packages.get(method_key, [])
    method_label = GEMS_PAYMENT_METHODS[method_key]

    lines = [f"{method_label}\n\n<b>باقات وأسعار الجواهر الحالية:</b>"]
    rows: list[list[InlineKeyboardButton]] = []
    if not items:
        lines.append("<i>لا توجد باقات مضافة بعد.</i>")
    else:
        for idx, pkg in enumerate(items):
            gems = int(pkg["gems"])
            price = str(pkg["price"])
            lines.append(f"• <b>{gems}</b> جوهرة 💎 ⟵ <b>{price}</b>")
            rows.append([
                _btn(f"✏️ سعر {gems} 💎 ({price})", callback_data=f"a_pts_ed:{method_key}:{idx}", style="primary"),
                _btn("🗑️ حذف", callback_data=f"a_pts_del:{method_key}:{idx}", style="danger"),
            ])

    rows.append([_btn("➕ إضافة باقة جواهر جديدة", callback_data=f"a_pts_add:{method_key}", style="success")])
    rows.append([_btn("⬅️ رجوع لإدارة شراء الجواهر", callback_data="a_pts_mng", style="primary")])
    rows.append([admin_home_btn()])

    try:
        await cb.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        await cb.message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("a_pts_m:"))
async def cb_a_pts_m(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    method_key = cb.data.split(":")[1]
    if method_key not in GEMS_PAYMENT_METHODS:
        return
    await _render_admin_gems_method_packages(cb, db, method_key)
    await cb.answer()


@router.callback_query(F.data.startswith("a_pts_add:"))
async def cb_a_pts_add(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    method_key = cb.data.split(":")[1]
    await state.update_data(pts_method=method_key)
    await state.set_state(AdminStates.add_pts_pkg_pts)
    await cb.message.answer(
        f"1️⃣ أرسل <b>عدد الجواهر</b> في هذه الباقة ({GEMS_PAYMENT_METHODS[method_key]})\n"
        f"مثال: <code>100</code>:",
        reply_markup=admin_cancel_home_kb(),
    )
    await cb.answer()


@router.message(AdminStates.add_pts_pkg_pts)
async def msg_a_pts_pkg_pts(message: Message, state: FSMContext) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أدخل عدداً صحيحاً للجواهر أكبر من 0:", reply_markup=admin_cancel_home_kb())
        return
    await state.update_data(pts_pkg_gems=int(raw))
    await state.set_state(AdminStates.add_pts_pkg_price)
    await message.answer(
        "2️⃣ أرسل <b>السعر</b> لهذه الباقة كما تريد ظهوره للمشتري\n"
        "مثال: <code>2 USDT</code> أو <code>3$</code> أو <code>100 نجمة ⭐</code>:",
        reply_markup=admin_cancel_home_kb(),
    )


@router.message(AdminStates.add_pts_pkg_price)
async def msg_a_pts_pkg_price(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    price_txt = (message.text or "").strip()
    if not price_txt or len(price_txt) > 50:
        await message.answer("⚠️ أدخل سعراً صالحاً:", reply_markup=admin_cancel_home_kb())
        return
    data = await state.get_data()
    method_key = str(data["pts_method"])
    gems = int(data["pts_pkg_gems"])

    packages = await db.get_gems_packages()
    packages.setdefault(method_key, []).append({"gems": gems, "price": price_txt})
    await db.save_gems_packages(packages)
    await state.clear()

    await message.answer(
        f"✅ تمت إضافة باقة <b>{gems}</b> جوهرة 💎 بسعر <b>{price_txt}</b> بنجاح!",
        reply_markup=await admin_kb(db),
    )


@router.callback_query(F.data.startswith("a_pts_ed:"))
async def cb_a_pts_ed(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    _, method_key, idx_str = cb.data.split(":")
    await state.update_data(pts_method=method_key, pts_idx=int(idx_str))
    await state.set_state(AdminStates.edit_pts_pkg_price)
    await cb.message.answer(
        "✏️ أرسل <b>السعر الجديد</b> لهذه الباقة (مثال: <code>2.5 USDT</code> أو <code>150 نجمة</code>):",
        reply_markup=admin_cancel_home_kb(),
    )
    await cb.answer()


@router.message(AdminStates.edit_pts_pkg_price)
async def msg_a_pts_ed_price(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    price_txt = (message.text or "").strip()
    if not price_txt or len(price_txt) > 50:
        await message.answer("⚠️ أدخل سعراً صالحاً:", reply_markup=admin_cancel_home_kb())
        return
    data = await state.get_data()
    method_key = str(data["pts_method"])
    idx = int(data["pts_idx"])

    packages = await db.get_gems_packages()
    items = packages.get(method_key, [])
    if 0 <= idx < len(items):
        items[idx]["price"] = price_txt
        await db.save_gems_packages(packages)

    await state.clear()
    await message.answer("✅ تم تحديث سعر باقة الجواهر بنجاح!", reply_markup=await admin_kb(db))


@router.callback_query(F.data.startswith("a_pts_del:"))
async def cb_a_pts_del(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    _, method_key, idx_str = cb.data.split(":")
    idx = int(idx_str)
    packages = await db.get_gems_packages()
    items = packages.get(method_key, [])
    if 0 <= idx < len(items):
        items.pop(idx)
        packages[method_key] = items
        await db.save_gems_packages(packages)
    await cb.answer("تم حذف الباقة.", show_alert=True)
    await _render_admin_gems_method_packages(cb, db, method_key)


# ================= قناة النشر التلقائي للمالك =================
@router.callback_query(F.data == "a_feed_ch")
async def cb_a_feed_ch(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    ch_id, ch_title = await db.get_feed_channel()
    await state.set_state(AdminStates.set_feed_ch)
    cur_txt = f"<b>{ch_title or ch_id}</b> (<code>{ch_id}</code>)" if ch_id else "<i>غير محددة</i>"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("🗑️ إلغاء ربط قناة النشر", callback_data="a_feed_ch_clear", style="danger")],
            [admin_home_btn()],
        ]
    )
    await cb.message.answer(
        f"📣 <b>تحديد قناة النشر التلقائي</b>\n"
        f"القناة الحالية: {cur_txt}\n\n"
        f"أرسل <code>@username</code> القناة أو <code>ID</code> القناة (مثال: <code>-1001234567890</code>).\n"
        f"⚠️ <i>يجب أن يكون البوت مشرفاً في القناة وله صلاحية إرسال الرسائل.</i>",
        reply_markup=kb,
    )
    await cb.answer()


@router.callback_query(F.data == "a_feed_ch_clear")
async def cb_a_feed_ch_clear(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.clear()
    await db.clear_feed_channel()
    await cb.answer("تم إلغاء ربط قناة النشر.", show_alert=True)
    await cb.message.answer("✅ تم إلغاء ربط قناة النشر التلقائي.", reply_markup=await admin_kb(db))


@router.message(AdminStates.set_feed_ch)
async def msg_a_feed_ch(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    if not message.bot:
        return
    target, _, label = parse_channel_target(message.text or "")
    if not target:
        await message.answer("⚠️ أرسل <code>@username</code> أو <code>ID</code> صحيح للقناة:", reply_markup=admin_cancel_home_kb())
        return
    try:
        chat_obj = await message.bot.get_chat(target)
        me = await message.bot.get_me()
        bot_member = await message.bot.get_chat_member(chat_id=chat_obj.id, user_id=me.id)
        if bot_member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
            await message.answer("⚠️ ارفع البوت كمشرف في القناة أولاً ثم أعد المحاولة:", reply_markup=admin_cancel_home_kb())
            return
        await db.set_feed_channel(str(chat_obj.id), str(chat_obj.title or label or target))
        await state.clear()
        await message.answer(
            f"✅ تم ربط قناة النشر التلقائي بنجاح:\n📢 <b>{chat_obj.title or target}</b> (<code>{chat_obj.id}</code>)",
            reply_markup=await admin_kb(db),
        )
    except Exception:
        await message.answer("⚠️ تعذر الوصول إلى القناة. تأكد من رفع البوت كمشرف ثم أعد المحاولة:", reply_markup=admin_cancel_home_kb())


# ================= إدارة الاشتراك الإجباري =================
@router.callback_query(F.data == "a_fsub")
async def cb_a_fsub(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.clear()
    channels = await db.get_forced_channels(active_only=False)
    lines = ["🔒 <b>إدارة الاشتراك الإجباري</b>\n"]
    rows: list[list[InlineKeyboardButton]] = []
    if not channels:
        lines.append("<i>لا توجد قنوات/مجموعات مضافة حالياً.</i>")
    else:
        for ch in channels:
            st = "🟢 مفعّل" if int(ch["is_active"]) == 1 else "🔴 معطّل"
            lines.append(f"• <b>{ch['title']}</b> — {st} (<code>{ch['chat_target']}</code>)")
            rows.append([
                _btn("🔄 تبديل", callback_data=f"a_fsub_tog:{ch['id']}", style="primary"),
                _btn("🗑️ حذف", callback_data=f"a_fsub_del:{ch['id']}", style="danger"),
            ])
    rows.append([_btn("➕ إضافة قناة/مجموعة إجبارية", callback_data="a_fsub_add", style="success")])
    rows.append([admin_home_btn()])
    try:
        await cb.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        await cb.message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data == "a_fsub_add")
async def cb_a_fsub_add(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.set_state(AdminStates.fsub_title)
    await cb.message.answer("1️⃣ أرسل اسم القناة أو المجموعة (مثال: <code>قناة الأخبار</code>):", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.fsub_title)
async def msg_a_fsub_title(message: Message, state: FSMContext) -> None:
    title = (message.text or "").strip()
    if len(title) < 2:
        await message.answer("⚠️ أرسل اسماً واضحاً:", reply_markup=admin_cancel_home_kb())
        return
    await state.update_data(fsub_title=title)
    await state.set_state(AdminStates.fsub_target)
    await message.answer("2️⃣ أرسل <code>@username</code> القناة/المجموعة أو <code>ID</code> الخاص بها:", reply_markup=admin_cancel_home_kb())


@router.message(AdminStates.fsub_target)
async def msg_a_fsub_target(message: Message, state: FSMContext) -> None:
    target, parsed_url, _ = parse_channel_target(message.text or "")
    raw_target = target or (message.text or "").strip()
    if not raw_target:
        await message.answer("⚠️ أرسل معرف القناة/المجموعة بشكل صحيح:", reply_markup=admin_cancel_home_kb())
        return
    await state.update_data(fsub_target=raw_target, fsub_parsed_url=parsed_url or "")
    await state.set_state(AdminStates.fsub_url)
    hint = f" (أو أرسل <code>تخطي</code> لاستخدام <code>{parsed_url}</code>)" if parsed_url else ""
    await message.answer(f"3️⃣ أرسل رابط الدعوة <code>https://t.me/...</code>{hint}:", reply_markup=admin_cancel_home_kb())


@router.message(AdminStates.fsub_url)
async def msg_a_fsub_url(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    data = await state.get_data()
    raw = (message.text or "").strip()
    url = str(data.get("fsub_parsed_url") or "") if raw.lower() in {"تخطي", "skip"} else raw
    if not url.startswith(("https://t.me/", "http://t.me/")):
        await message.answer("⚠️ أرسل رابطاً صحيحاً يبدأ بـ <code>https://t.me/</code>:", reply_markup=admin_cancel_home_kb())
        return
    ok, msg = await db.add_forced_channel(str(data["fsub_title"]), str(data["fsub_target"]), url)
    await state.clear()
    await message.answer(f"{'✅' if ok else '⚠️'} {msg}", reply_markup=await admin_kb(db))


@router.callback_query(F.data.startswith("a_fsub_tog:"))
async def cb_a_fsub_tog(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await db.toggle_forced_channel(int(cb.data.split(":")[1]))
    await cb.answer("تم تحديث الحالة.")
    await cb_a_fsub(cb, state, db)


@router.callback_query(F.data.startswith("a_fsub_del:"))
async def cb_a_fsub_del(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await db.delete_forced_channel(int(cb.data.split(":")[1]))
    await cb.answer("تم الحذف.")
    await cb_a_fsub(cb, state, db)


# ================= الأقسام =================
@router.callback_query(F.data == "a_sec_add")
async def cb_a_sec_add(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.set_state(AdminStates.add_sec)
    await cb.message.answer("أرسل اسم القسم الجديد:", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.add_sec)
async def msg_a_sec_add(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    ok, msg = await db.create_section(message.text or "")
    await state.clear()
    await message.answer(f"{'✅' if ok else '⚠️'} {msg}", reply_markup=await admin_kb(db))


@router.callback_query(F.data == "a_sec_mng")
async def cb_a_sec_mng(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    secs = await db.get_sections(active_only=False)
    rows = []
    for s in secs:
        st = "🟢" if int(s["is_active"]) == 1 else "🔴"
        rows.append([
            _btn(f"{st} {s['name']}", callback_data=f"a_s_tog:{s['id']}", style="primary"),
            _btn("✏️", callback_data=f"a_s_ren:{s['id']}", style="success"),
            _btn("🖼️", callback_data=f"a_s_med:{s['id']}", style="primary"),
            _btn("🗑️", callback_data=f"a_s_del:{s['id']}", style="danger"),
        ])
    rows.append([admin_home_btn()])
    txt = "📂 <b>إدارة الأقسام</b> (🟢 مفعّل / 🔴 معطّل | ✏️ اسم | 🖼️ صورة/فيديو | 🗑️ حذف):"
    try:
        await cb.message.edit_text(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        await cb.message.answer(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("a_s_tog:"))
async def cb_a_s_tog(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await db.toggle_section(int(cb.data.split(":")[1]))
    await cb_a_sec_mng(cb, db)


@router.callback_query(F.data.startswith("a_s_ren:"))
async def cb_a_s_ren(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.update_data(ren_sec_id=int(cb.data.split(":")[1]))
    await state.set_state(AdminStates.ren_sec)
    await cb.message.answer("أرسل الاسم الجديد للقسم:", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.ren_sec)
async def msg_a_s_ren(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    data = await state.get_data()
    ok, msg = await db.update_section_name(int(data["ren_sec_id"]), message.text or "")
    await state.clear()
    await message.answer(f"{'✅' if ok else '⚠️'} {msg}", reply_markup=await admin_kb(db))


@router.callback_query(F.data.startswith("a_s_med:"))
async def cb_a_s_med(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    sec_id = int(cb.data.split(":")[1])
    await state.update_data(media_sec_id=sec_id)
    await state.set_state(AdminStates.set_sec_media)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("🗑️ إزالة صورة/فيديو القسم", callback_data=f"a_s_med_clr:{sec_id}", style="danger")],
            [admin_home_btn()],
        ]
    )
    await cb.message.answer("📤 أرسل <b>صورة</b> أو <b>فيديو</b> لعرضه عند دخول المستخدم إلى هذا القسم:", reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("a_s_med_clr:"))
async def cb_a_s_med_clr(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    sec_id = int(cb.data.split(":")[1])
    await db.update_section_media(sec_id, None, "photo")
    await state.clear()
    await cb.answer("تمت إزالة وسائط القسم.", show_alert=True)
    await cb_a_sec_mng(cb, db)


@router.message(AdminStates.set_sec_media)
async def msg_a_s_med(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    data = await state.get_data()
    sec_id = int(data["media_sec_id"])
    if message.photo:
        await db.update_section_media(sec_id, message.photo[-1].file_id, "photo")
    elif message.video:
        await db.update_section_media(sec_id, message.video.file_id, "video")
    else:
        await message.answer("⚠️ أرسل صورة أو فيديو صالحاً:", reply_markup=admin_cancel_home_kb())
        return
    await state.clear()
    await message.answer("✅ تم حفظ صورة/فيديو القسم بنجاح.", reply_markup=await admin_kb(db))


@router.callback_query(F.data.startswith("a_s_del:"))
async def cb_a_s_del(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await db.delete_section(int(cb.data.split(":")[1]))
    await cb_a_sec_mng(cb, db)


# ================= إضافة منتج للمالك (مع اختيار العملة: نقاط أو جواهر) =================
@router.callback_query(F.data == "a_pr_add")
async def cb_a_pr_add(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    secs = await db.get_sections(active_only=False)
    if not secs:
        await cb.answer("أنشئ قسماً أولاً.", show_alert=True)
        return
    rows = [[_btn(s["name"], callback_data=f"a_np_s:{s['id']}", style="primary")] for s in secs]
    rows.append([admin_home_btn()])
    await cb.message.answer("اختر القسم للمنتج الجديد:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("a_np_s:"))
async def cb_a_np_s(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.update_data(np_sec=int(cb.data.split(":")[1]))
    await state.set_state(AdminStates.np_name)
    await cb.message.answer("1️⃣ أرسل اسم المنتج:", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.np_name)
async def msg_a_np_name(message: Message, state: FSMContext) -> None:
    await state.update_data(np_name=(message.text or "").strip())
    await state.set_state(AdminStates.np_desc)
    await message.answer("2️⃣ أرسل وصف المنتج:", reply_markup=admin_cancel_home_kb())


@router.message(AdminStates.np_desc)
async def msg_a_np_desc(message: Message, state: FSMContext) -> None:
    await state.update_data(np_desc=(message.text or "").strip())
    await state.set_state(AdminStates.np_photo)
    await message.answer(
        "3️⃣ أرسل صورة أو فيديو المنتج، أو اضغط تخطي:",
        reply_markup=admin_skip_or_cancel_kb("a_np_skip_photo"),
    )


@router.callback_query(AdminStates.np_photo, F.data == "a_np_skip_photo")
async def cb_a_np_skip_photo(cb: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(np_photo=None, np_media_type="photo")
    await state.set_state(AdminStates.np_currency)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("💰 تسعير بالنقاط", callback_data="a_np_cur:points", style="primary")],
            [_btn("💎 تسعير بالجواهر", callback_data="a_np_cur:gems", style="success")],
            [admin_home_btn()],
        ]
    )
    await cb.message.answer("4️⃣ اختر عملة تسعير المنتج:", reply_markup=kb)
    await cb.answer()


@router.message(AdminStates.np_photo)
async def msg_a_np_photo(message: Message, state: FSMContext) -> None:
    media_id: Optional[str] = None
    media_type = "photo"
    if message.photo:
        media_id = message.photo[-1].file_id
        media_type = "photo"
    elif message.video:
        media_id = message.video.file_id
        media_type = "video"
    else:
        await message.answer("⚠️ أرسل صورة أو فيديو، أو اضغط تخطي:", reply_markup=admin_skip_or_cancel_kb("a_np_skip_photo"))
        return
    await state.update_data(np_photo=media_id, np_media_type=media_type)
    await state.set_state(AdminStates.np_currency)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("💰 تسعير بالنقاط", callback_data="a_np_cur:points", style="primary")],
            [_btn("💎 تسعير بالجواهر", callback_data="a_np_cur:gems", style="success")],
            [admin_home_btn()],
        ]
    )
    await message.answer("4️⃣ اختر عملة تسعير المنتج:", reply_markup=kb)


@router.callback_query(F.data.startswith("a_np_cur:"))
async def cb_a_np_cur(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    cur = cb.data.split(":")[1]
    if cur not in {"points", "gems"}:
        return
    await state.update_data(np_currency=cur)
    await state.set_state(AdminStates.np_price)
    cur_lbl = "جواهر 💎" if cur == "gems" else "نقاط"
    await cb.message.answer(f"5️⃣ أرسل سعر المنتج بالـ <b>{cur_lbl}</b> (رقم أكبر من 0):", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.np_price)
async def msg_a_np_price(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أدخل رقماً أكبر من 0:", reply_markup=admin_cancel_home_kb())
        return
    await state.update_data(np_price=int(raw))
    await state.set_state(AdminStates.np_qty_mode)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("🔢 كمية محددة", callback_data="a_np_qmode:finite", style="primary")],
            [_btn("♾️ كمية لانهائية", callback_data="a_np_qmode:unlimited", style="success")],
            [admin_home_btn()],
        ]
    )
    await message.answer("6️⃣ اختر نوع كمية المنتج:", reply_markup=kb)


@router.callback_query(F.data.startswith("a_np_qmode:"))
async def cb_a_np_qmode(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    mode = cb.data.split(":")[1]
    if mode == "unlimited":
        await state.update_data(np_is_unlimited=True, np_qty=-1)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [_btn("⚡ تلقائي", callback_data="a_np_d:auto", style="primary")],
                [_btn("🛠️ يدوي", callback_data="a_np_d:manual", style="success")],
                [admin_home_btn()],
            ]
        )
        await cb.message.answer("7️⃣ اختر نوع التسليم:", reply_markup=kb)
    else:
        await state.update_data(np_is_unlimited=False)
        await state.set_state(AdminStates.np_qty_num)
        await cb.message.answer("7️⃣ أرسل كمية المنتج (رقم أكبر من 0):", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.np_qty_num)
async def msg_a_np_qty_num(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أدخل رقماً صحيحاً أكبر من 0:", reply_markup=admin_cancel_home_kb())
        return
    await state.update_data(np_qty=int(raw), np_is_unlimited=False)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("⚡ تلقائي", callback_data="a_np_d:auto", style="primary")],
            [_btn("🛠️ يدوي", callback_data="a_np_d:manual", style="success")],
            [admin_home_btn()],
        ]
    )
    await message.answer("8️⃣ اختر نوع التسليم:", reply_markup=kb)


@router.callback_query(F.data.startswith("a_np_d:"))
async def cb_a_np_d(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    dtype = cb.data.split(":")[1]
    await state.update_data(np_del=dtype)
    if dtype == "manual":
        await state.set_state(AdminStates.np_handler_username)
        await cb.message.answer(
            "أرسل <b>يوزر الشخص المسؤول عن تسليم هذا المنتج</b> (مثال: <code>@username</code>):",
            reply_markup=admin_cancel_home_kb(),
        )
        await cb.answer()
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("🌐 عام", callback_data="a_np_v:public", style="primary")],
            [_btn("🕵️ مخفي التفاصيل", callback_data="a_np_v:hidden_details", style="success")],
            [_btn("🔐 مخفي بالكامل", callback_data="a_np_v:completely_hidden", style="primary")],
            [admin_home_btn()],
        ]
    )
    await cb.message.answer("اختر مستوى الظهور:", reply_markup=kb)
    await cb.answer()


@router.message(AdminStates.np_handler_username)
async def msg_a_np_handler_username(message: Message, state: FSMContext) -> None:
    clean = normalize_telegram_username(message.text)
    if not clean:
        await message.answer("⚠️ أرسل يوزر تيليجرام صحيحاً (مثال: <code>@username</code>):", reply_markup=admin_cancel_home_kb())
        return
    await state.update_data(np_handler_username=clean)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("🌐 عام", callback_data="a_np_v:public", style="primary")],
            [_btn("🕵️ مخفي التفاصيل", callback_data="a_np_v:hidden_details", style="success")],
            [_btn("🔐 مخفي بالكامل", callback_data="a_np_v:completely_hidden", style="primary")],
            [admin_home_btn()],
        ]
    )
    await message.answer("اختر مستوى الظهور:", reply_markup=kb)


@router.callback_query(F.data.startswith("a_np_v:"))
async def cb_a_np_v(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    vis = cb.data.split(":")[1]
    d = await state.get_data()
    is_unlim = bool(d.get("np_is_unlimited", False))
    qty_val = -1 if is_unlim else int(d.get("np_qty", 1))
    currency = str(d.get("np_currency") or "points")
    ok, msg, prod = await db.create_product(
        section_id=int(d["np_sec"]),
        name=str(d["np_name"]),
        description=str(d["np_desc"]),
        price_points=int(d["np_price"]),
        stock_qty=qty_val,
        is_unlimited_qty=is_unlim,
        delivery_type=str(d["np_del"]),
        visibility=vis,
        photo_file_id=d.get("np_photo"),
        media_type=str(d.get("np_media_type") or "photo"),
        delivery_handler_username=d.get("np_handler_username"),
        currency=currency,
    )
    await state.clear()
    if not ok or not prod:
        await cb.message.answer(f"⚠️ {msg}", reply_markup=await admin_kb(db))
        await cb.answer()
        return

    if cb.bot and vis != "completely_hidden":
        await publish_new_product_to_channel(cb.bot, db, prod)

    if d["np_del"] == "auto":
        await state.set_state(AdminStates.np_stock)
        await state.update_data(stock_pid=int(prod["id"]))
        await cb.message.answer(
            f"✅ {msg}\n"
            f"العملة: <b>{format_currency_label(currency)}</b> | الكمية: <b>{format_quantity_label(prod)}</b>\n"
            f"أرسل الآن <b>محتوى التسليم التلقائي المخفي</b> (نص، ملف، صورة، أو فيديو — ولن يظهر في المتجر بل يُسلَّم للمشتري فقط):",
            reply_markup=admin_cancel_home_kb(),
        )
    else:
        extra = f"\n🔐 الرمز الخاص: <code>{prod['special_code']}</code>" if prod.get("special_code") else ""
        await cb.message.answer(
            f"✅ {msg} (العملة: <b>{format_currency_label(currency)}</b> | الكمية: <b>{format_quantity_label(prod)}</b>){extra}",
            reply_markup=await admin_kb(db),
        )
    await cb.answer()


@router.message(AdminStates.np_stock)
async def msg_a_np_stock(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    serialized = serialize_delivery_message(message)
    if not serialized:
        await message.answer("⚠️ أرسل نصاً أو ملفاً أو صورة أو فيديو صالحاً للتسليم التلقائي:", reply_markup=admin_cancel_home_kb())
        return
    d = await state.get_data()
    items = parse_delivery_payload(serialized)
    ok, msg, _ = await db.add_inventory(int(d["stock_pid"]), items)
    await state.clear()
    await message.answer(f"{'✅' if ok else '⚠️'} {msg}", reply_markup=await admin_kb(db))


# ================= تعديل / حذف المنتجات =================
@router.callback_query(F.data == "a_pr_list")
async def cb_a_pr_list(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    prods = await db.get_all_products()
    rows = [
        [
            _btn(
                f"{p['name']} ({format_price_display(int(p['price_points']), p.get('currency'))} | {format_quantity_label(p)})",
                callback_data=f"a_pe:{p['id']}",
                style="primary",
            )
        ]
        for p in prods[:30]
    ]
    rows.append([admin_home_btn()])
    await cb.message.answer("اختر منتجاً لتعديله أو حذفه:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("a_pe:"))
async def cb_a_pe(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    pid = int(cb.data.split(":")[1])
    p = await db.get_product(pid)
    if not p:
        await cb.answer("غير موجود.", show_alert=True)
        return
    cur = str(p.get("currency") or "points")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("✏️ الاسم", callback_data=f"a_pef:{pid}:name", style="primary"), _btn("📝 الوصف", callback_data=f"a_pef:{pid}:description", style="primary")],
            [_btn("💲 السعر", callback_data=f"a_pef:{pid}:price_points", style="success"), _btn("📦 الكمية", callback_data=f"a_pe_qty:{pid}", style="success")],
            [_btn(f"🔄 العملة ({format_currency_label(cur)})", callback_data=f"a_pe_cur:{pid}", style="primary"), _btn("🖼️ صورة/فيديو", callback_data=f"a_pef:{pid}:photo_file_id", style="primary")],
            [_btn("🛠️ يوزر المُسلِّم", callback_data=f"a_pef:{pid}:delivery_handler_username", style="primary")],
            [_btn("👁️ عام", callback_data=f"a_pev:{pid}:public", style="primary"), _btn("🕵️ مخفي التفاصيل", callback_data=f"a_pev:{pid}:hidden_details", style="primary")],
            [_btn("🔐 مخفي بالكامل", callback_data=f"a_pev:{pid}:completely_hidden", style="success")],
            [_btn("🗑️ حذف المنتج", callback_data=f"a_pdel:{pid}", style="danger")],
            [admin_home_btn()],
        ]
    )
    code_line = f"\n🔐 الرمز الخاص: <code>{p['special_code']}</code>" if p.get("special_code") else ""
    handler_line = f"\n🛠️ المُسلِّم: <b>@{p['delivery_handler_username']}</b>" if p.get("delivery_handler_username") else ""
    await cb.message.answer(
        f"تعديل: <b>{p['name']}</b> | السعر: <b>{format_price_display(int(p['price_points']), cur)}</b> | الكمية: <b>{format_quantity_label(p)}</b>{handler_line}{code_line}",
        reply_markup=kb,
    )
    await cb.answer()


@router.callback_query(F.data.startswith("a_pe_cur:"))
async def cb_a_pe_cur(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    pid = int(cb.data.split(":")[1])
    p = await db.get_product(pid)
    if not p:
        return
    nxt = "gems" if str(p.get("currency") or "points") == "points" else "points"
    await db.update_product(pid, "currency", nxt)
    await cb.answer(f"تم تغيير العملة إلى {format_currency_label(nxt)}", show_alert=True)
    await cb_a_pe(cb, db)


@router.callback_query(F.data.startswith("a_pe_qty:"))
async def cb_a_pe_qty(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    pid = int(cb.data.split(":")[1])
    await state.update_data(edit_qty_pid=pid)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("♾️ جعل الكمية لانهائية", callback_data=f"a_pe_qinf:{pid}", style="success")],
            [admin_home_btn()],
        ]
    )
    await state.set_state(AdminStates.edit_qty_num)
    await cb.message.answer("أرسل الكمية الجديدة (رقم صحيح ≥ 0)، أو اضغط لانهائي:", reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("a_pe_qinf:"))
async def cb_a_pe_qinf(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    pid = int(cb.data.split(":")[1])
    ok, msg = await db.update_product_quantity(pid, -1, True)
    await state.clear()
    await cb.message.answer(f"{'✅' if ok else '⚠️'} {msg}", reply_markup=await admin_kb(db))
    await cb.answer()


@router.message(AdminStates.edit_qty_num)
async def msg_a_pe_qty_num(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("⚠️ أدخل رقماً صحيحاً (0 أو أكثر):", reply_markup=admin_cancel_home_kb())
        return
    d = await state.get_data()
    ok, msg = await db.update_product_quantity(int(d["edit_qty_pid"]), int(raw), False)
    await state.clear()
    await message.answer(f"{'✅' if ok else '⚠️'} {msg}", reply_markup=await admin_kb(db))


@router.callback_query(F.data.startswith("a_pef:"))
async def cb_a_pef(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    _, pid, field = cb.data.split(":")
    await state.update_data(ep_id=int(pid), ep_field=field)
    await state.set_state(AdminStates.edit_prod)
    prompt = (
        "أرسل الصورة أو الفيديو الجديد للمنتج:"
        if field == "photo_file_id"
        else "أرسل يوزر الشخص المسؤول عن التسليم (مثال: <code>@username</code>):"
        if field == "delivery_handler_username"
        else "أرسل القيمة الجديدة:"
    )
    await cb.message.answer(prompt, reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.edit_prod)
async def msg_a_edit_prod(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    d = await state.get_data()
    field = str(d["ep_field"])
    pid = int(d["ep_id"])
    if field == "photo_file_id":
        if message.photo:
            await db.update_product(pid, "media_type", "photo")
            val: Any = message.photo[-1].file_id
        elif message.video:
            await db.update_product(pid, "media_type", "video")
            val = message.video.file_id
        else:
            await message.answer("⚠️ أرسل صورة أو فيديو صالحاً:", reply_markup=admin_cancel_home_kb())
            return
    elif field == "price_points":
        raw = (message.text or "").strip()
        if not raw.isdigit() or int(raw) <= 0:
            await message.answer("⚠️ أدخل رقماً أكبر من 0:", reply_markup=admin_cancel_home_kb())
            return
        val = int(raw)
    else:
        val = (message.text or "").strip()
    ok, msg = await db.update_product(pid, field, val)
    await state.clear()
    await message.answer(f"{'✅' if ok else '⚠️'} {msg}", reply_markup=await admin_kb(db))


@router.callback_query(F.data.startswith("a_pev:"))
async def cb_a_pev(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    _, pid, vis = cb.data.split(":")
    ok, msg = await db.update_product(int(pid), "visibility", vis)
    await cb.answer(msg, show_alert=True)
    if ok:
        await cb_a_pe(cb, db)


@router.callback_query(F.data.startswith("a_pdel:"))
async def cb_a_pdel(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await db.delete_product(int(cb.data.split(":")[1]))
    await cb.answer("تم حذف المنتج.", show_alert=True)
    await cb_a_pr_list(cb, db)


# ================= المخزون والطلبات المعلقة =================
@router.callback_query(F.data == "a_inv")
async def cb_a_inv(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    prods = [p for p in await db.get_all_products() if p["delivery_type"] == "auto"]
    rows = []
    for p in prods:
        c = await db.get_inventory_counts(int(p["id"]))
        rows.append([_btn(f"{p['name']} (متاح:{c['available']} | مباع:{c['sold']})", callback_data=f"a_inv_p:{p['id']}", style="primary")])
    rows.append([admin_home_btn()])
    await cb.message.answer("اختر منتجاً لإضافة محتوى تسليم تلقائي مخفي:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("a_inv_p:"))
async def cb_a_inv_p(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.update_data(inv_pid=int(cb.data.split(":")[1]))
    await state.set_state(AdminStates.add_stock)
    await cb.message.answer("أرسل محتوى التسليم التلقائي المخفي (نص، ملف، صورة، أو فيديو):", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.add_stock)
async def msg_a_add_stock(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    serialized = serialize_delivery_message(message)
    if not serialized:
        await message.answer("⚠️ أرسل نصاً أو ملفاً أو صورة أو فيديو صالحاً:", reply_markup=admin_cancel_home_kb())
        return
    d = await state.get_data()
    items = parse_delivery_payload(serialized)
    ok, msg, _ = await db.add_inventory(int(d["inv_pid"]), items)
    await state.clear()
    await message.answer(f"{'✅' if ok else '⚠️'} {msg}", reply_markup=await admin_kb(db))


@router.callback_query(F.data == "a_ord_p")
async def cb_a_ord_p(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    ords = await db.get_pending_orders()
    if not ords:
        await cb.message.answer("لا توجد طلبات معلقة.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[admin_home_btn()]]))
        await cb.answer()
        return
    for o in ords:
        uname = format_username_display(o.get("username"), "غير متوفر")
        price_lbl = format_price_display(int(o["price_points"]), o.get("currency"))
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [_btn("✅ قبول وتسليم", callback_data=f"a_o_acc:{o['id']}", style="success"), _btn("❌ رفض وإرجاع", callback_data=f"a_o_rej:{o['id']}", style="danger")]
            ]
        )
        await cb.message.answer(
            f"🧾 <code>{o['order_uid']}</code> (#{o['id']})\n👤 {o['full_name']} ({uname} / <code>{o['user_id']}</code>)\n🏷️ {o['product_name']} — <b>{price_lbl}</b>",
            reply_markup=kb,
        )
    await cb.answer()


@router.callback_query(F.data.startswith("a_o_acc:"))
async def cb_a_o_acc(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.update_data(ord_id=int(cb.data.split(":")[1]))
    await state.set_state(AdminStates.ord_acc)
    await cb.message.answer("أرسل محتوى التسليم للمشتري (نص، ملف، صورة، أو فيديو):", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.ord_acc)
async def msg_a_o_acc(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    serialized = serialize_delivery_message(message)
    if not serialized:
        await message.answer("⚠️ أرسل نصاً أو ملفاً أو صورة أو فيديو صالحاً للتسليم:", reply_markup=admin_cancel_home_kb())
        return
    d = await state.get_data()
    ok, msg, order = await db.approve_order(int(d["ord_id"]), serialized)
    await state.clear()
    if ok and order and message.bot:
        try:
            header_html = f"🎉 تم قبول طلبك <code>{order['order_uid']}</code> (<b>{order['product_name']}</b>)!"
            await send_delivery_to_chat(message.bot, int(order["user_id"]), header_html, serialized)
        except Exception:
            pass
    await message.answer(f"{'✅' if ok else '⚠️'} {msg}", reply_markup=await admin_kb(db))


@router.callback_query(F.data.startswith("a_o_rej:"))
async def cb_a_o_rej(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.update_data(ord_id=int(cb.data.split(":")[1]))
    await state.set_state(AdminStates.ord_rej)
    await cb.message.answer("أرسل سبب الرفض (سيتم إرجاع الرصيد تلقائياً):", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.ord_rej)
async def msg_a_o_rej(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    d = await state.get_data()
    reason = (message.text or "").strip() or "مرفوض من الإدارة"
    ok, msg, order = await db.reject_order(int(d["ord_id"]), reason)
    await state.clear()
    if ok and order and message.bot:
        try:
            price_lbl = format_price_display(int(order["price_points"]), order.get("currency"))
            await message.bot.send_message(
                int(order["user_id"]),
                f"❌ تم رفض طلبك <code>{order['order_uid']}</code> ({order['product_name']}).\nالسبب: {reason}\n💰 تم إرجاع <b>{price_lbl}</b>.",
            )
        except Exception:
            pass
    await message.answer(f"{'✅' if ok else '⚠️'} {msg}", reply_markup=await admin_kb(db))


# ================= أكواد النقاط وأكواد الجواهر =================
@router.callback_query(F.data == "a_promo")
async def cb_a_promo(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.clear()
    try:
        await cb.message.edit_text("🎟️ <b>إدارة أكواد النقاط والجواهر</b>", reply_markup=promo_menu_kb())
    except Exception:
        await cb.message.answer("🎟️ <b>إدارة أكواد النقاط والجواهر</b>", reply_markup=promo_menu_kb())
    await cb.answer()


@router.callback_query(F.data == "a_prm_add")
async def cb_a_prm_add(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.clear()
    await state.set_state(AdminStates.promo_points)
    await cb.message.answer("1️⃣ أرسل <b>عدد النقاط</b> لكل مستخدم في الكود:", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.promo_points)
async def msg_a_promo_points(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أدخل رقماً صحيحاً أكبر من 0 لعدد النقاط:", reply_markup=admin_cancel_home_kb())
        return
    await state.update_data(promo_points=int(raw))
    await state.set_state(AdminStates.promo_users)
    await message.answer("2️⃣ أرسل <b>عدد الأشخاص</b> المسموح لهم باستخدام الكود:", reply_markup=admin_cancel_home_kb())


@router.message(AdminStates.promo_users)
async def msg_a_promo_users(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أدخل رقماً صحيحاً أكبر من 0 لعدد الأشخاص:", reply_markup=admin_cancel_home_kb())
        return
    await state.update_data(promo_max_uses=int(raw))
    await state.set_state(AdminStates.promo_code)
    await message.answer(
        "3️⃣ أرسل <b>الكود</b> الذي تريد إنشاءه (بدون مسافات)، أو اضغط <b>تلقائي</b>:",
        reply_markup=admin_auto_code_or_cancel_kb("a_prm_auto"),
    )


@router.callback_query(AdminStates.promo_code, F.data == "a_prm_auto")
async def cb_a_prm_auto(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    data = await state.get_data()
    pts = int(data["promo_points"])
    max_u = int(data["promo_max_uses"])
    code = f"PTS-{uuid.uuid4().hex[:8].upper()}"
    ok, msg, row = await db.create_promo_code(code, pts, max_u)
    await state.clear()
    if not ok or not row:
        await cb.message.answer(f"⚠️ {msg}", reply_markup=promo_menu_kb())
        await cb.answer()
        return
    await cb.message.answer(
        f"✅ <b>تم إنشاء كود النقاط تلقائياً</b>\n\n"
        f"🎟️ الكود: <code>{row['code']}</code>\n"
        f"💎 النقاط: <b>{row['points']}</b> نقطة\n"
        f"👥 الحد الأقصى: <b>{row['max_uses']}</b> مستخدم",
        reply_markup=promo_menu_kb(),
    )
    await cb.answer()


@router.message(AdminStates.promo_code)
async def msg_a_promo_code(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    data = await state.get_data()
    pts = int(data["promo_points"])
    max_u = int(data["promo_max_uses"])
    ok, msg, row = await db.create_promo_code(message.text or "", pts, max_u)
    await state.clear()
    if not ok or not row:
        await message.answer(f"⚠️ {msg}", reply_markup=promo_menu_kb())
        return
    await message.answer(
        f"✅ <b>تم إنشاء كود النقاط بنجاح</b>\n\n"
        f"🎟️ الكود: <code>{row['code']}</code>\n"
        f"💎 النقاط: <b>{row['points']}</b> نقطة\n"
        f"👥 الحد الأقصى: <b>{row['max_uses']}</b> مستخدم",
        reply_markup=promo_menu_kb(),
    )


@router.callback_query(F.data == "a_prm_list")
async def cb_a_prm_list(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    promos = await db.get_promo_codes()
    rows: list[list[InlineKeyboardButton]] = []
    if not promos:
        txt = "📋 لا توجد أكواد نقاط حالياً."
    else:
        lines = ["📋 <b>أكواد النقاط الحالية:</b>\n"]
        for p in promos[:25]:
            st = "🟢 نشط" if int(p["is_active"]) == 1 and int(p["used_count"]) < int(p["max_uses"]) else "🔴 منتهي"
            lines.append(f"• <code>{p['code']}</code> | <b>{p['points']}</b> ن | {p['used_count']}/{p['max_uses']} | {st}")
            rows.append([_btn(f"🗑️ حذف {p['code']}", callback_data=f"a_prm_del:{p['id']}", style="danger")])
        txt = "\n".join(lines)
    rows.append([_btn("⬅️ رجوع", callback_data="a_promo", style="primary")])
    rows.append([admin_home_btn()])
    try:
        await cb.message.edit_text(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        await cb.message.answer(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("a_prm_del:"))
async def cb_a_prm_del(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await db.delete_promo_code(int(cb.data.split(":")[1]))
    await cb.answer("تم حذف الكود.", show_alert=True)
    await cb_a_prm_list(cb, db)


# --- أكواد الجواهر ---
@router.callback_query(F.data == "a_gprm_add")
async def cb_a_gprm_add(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.clear()
    await state.set_state(AdminStates.gem_promo_gems)
    await cb.message.answer("1️⃣ أرسل <b>عدد الجواهر</b> لكل مستخدم في الكود:", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.gem_promo_gems)
async def msg_a_gprm_gems(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أدخل رقماً صحيحاً أكبر من 0 لعدد الجواهر:", reply_markup=admin_cancel_home_kb())
        return
    await state.update_data(gem_promo_gems=int(raw))
    await state.set_state(AdminStates.gem_promo_users)
    await message.answer("2️⃣ أرسل <b>عدد الأشخاص</b> المسموح لهم باستخدام الكود:", reply_markup=admin_cancel_home_kb())


@router.message(AdminStates.gem_promo_users)
async def msg_a_gprm_users(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أدخل رقماً صحيحاً أكبر من 0 لعدد الأشخاص:", reply_markup=admin_cancel_home_kb())
        return
    await state.update_data(gem_promo_max_uses=int(raw))
    await state.set_state(AdminStates.gem_promo_code)
    await message.answer(
        "3️⃣ أرسل <b>كود الجواهر</b> (بدون مسافات)، أو اضغط <b>تلقائي</b>:",
        reply_markup=admin_auto_code_or_cancel_kb("a_gprm_auto"),
    )


@router.callback_query(AdminStates.gem_promo_code, F.data == "a_gprm_auto")
async def cb_a_gprm_auto(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    data = await state.get_data()
    gems = int(data["gem_promo_gems"])
    max_u = int(data["gem_promo_max_uses"])
    code = f"GEM-{uuid.uuid4().hex[:8].upper()}"
    ok, msg, row = await db.create_gem_promo_code(code, gems, max_u)
    await state.clear()
    if not ok or not row:
        await cb.message.answer(f"⚠️ {msg}", reply_markup=promo_menu_kb())
        await cb.answer()
        return
    await cb.message.answer(
        f"✅ <b>تم إنشاء كود الجواهر تلقائياً</b>\n\n"
        f"🎟️ الكود: <code>{row['code']}</code>\n"
        f"💎 الجواهر: <b>{row['gems']}</b> جوهرة\n"
        f"👥 الحد الأقصى: <b>{row['max_uses']}</b> مستخدم",
        reply_markup=promo_menu_kb(),
    )
    await cb.answer()


@router.message(AdminStates.gem_promo_code)
async def msg_a_gprm_code(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    data = await state.get_data()
    gems = int(data["gem_promo_gems"])
    max_u = int(data["gem_promo_max_uses"])
    ok, msg, row = await db.create_gem_promo_code(message.text or "", gems, max_u)
    await state.clear()
    if not ok or not row:
        await message.answer(f"⚠️ {msg}", reply_markup=promo_menu_kb())
        return
    await message.answer(
        f"✅ <b>تم إنشاء كود الجواهر بنجاح</b>\n\n"
        f"🎟️ الكود: <code>{row['code']}</code>\n"
        f"💎 الجواهر: <b>{row['gems']}</b> جوهرة\n"
        f"👥 الحد الأقصى: <b>{row['max_uses']}</b> مستخدم",
        reply_markup=promo_menu_kb(),
    )


@router.callback_query(F.data == "a_gprm_list")
async def cb_a_gprm_list(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    promos = await db.get_gem_promo_codes()
    rows: list[list[InlineKeyboardButton]] = []
    if not promos:
        txt = "📋 لا توجد أكواد جواهر حالياً."
    else:
        lines = ["📋 <b>أكواد الجواهر الحالية:</b>\n"]
        for p in promos[:25]:
            st = "🟢 نشط" if int(p["is_active"]) == 1 and int(p["used_count"]) < int(p["max_uses"]) else "🔴 منتهي"
            lines.append(f"• <code>{p['code']}</code> | <b>{p['gems']}</b> 💎 | {p['used_count']}/{p['max_uses']} | {st}")
            rows.append([_btn(f"🗑️ حذف {p['code']}", callback_data=f"a_gprm_del:{p['id']}", style="danger")])
        txt = "\n".join(lines)
    rows.append([_btn("⬅️ رجوع", callback_data="a_promo", style="primary")])
    rows.append([admin_home_btn()])
    try:
        await cb.message.edit_text(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        await cb.message.answer(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("a_gprm_del:"))
async def cb_a_gprm_del(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await db.delete_gem_promo_code(int(cb.data.split(":")[1]))
    await cb.answer("تم حذف كود الجواهر.", show_alert=True)
    await cb_a_gprm_list(cb, db)


# ================= الإعدادات والمستخدمون والإشعارات =================
@router.callback_query(F.data == "a_ref")
async def cb_a_ref(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.set_state(AdminStates.set_ref)
    await cb.message.answer("أرسل مكافأة الإحالة الجديدة (رقم):", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.set_ref)
async def msg_a_ref(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("⚠️ أرسل رقماً صحيحاً.", reply_markup=admin_cancel_home_kb())
        return
    await db.set_setting("referral_reward", raw)
    await state.clear()
    await message.answer(f"✅ تم تحديث مكافأة الإحالة إلى {raw} نقطة.", reply_markup=await admin_kb(db))


@router.callback_query(F.data == "a_lfee")
async def cb_a_lfee(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.set_state(AdminStates.set_listing_fee)
    await cb.message.answer("أرسل رسوم نشر الإعلان في سوق الأعضاء (رقم):", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.set_listing_fee)
async def msg_a_lfee(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("⚠️ أرسل رقماً صحيحاً.", reply_markup=admin_cancel_home_kb())
        return
    await db.set_setting("listing_fee", raw)
    await state.clear()
    await message.answer(f"✅ تم تحديث رسوم النشر إلى {raw} نقطة.", reply_markup=await admin_kb(db))


@router.callback_query(F.data == "a_pcost")
async def cb_a_pcost(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.set_state(AdminStates.set_promo_cost)
    await cb.message.answer("أرسل تكلفة تمويل العضو الواحد في القنوات (رقم أكبر من 0):", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.set_promo_cost)
async def msg_a_pcost(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أرسل رقماً أكبر من 0.", reply_markup=admin_cancel_home_kb())
        return
    await db.set_setting("promo_cost_per_member", raw)
    await state.clear()
    await message.answer(f"✅ تم تحديث سعر التمويل إلى {raw} نقطة لكل عضو.", reply_markup=await admin_kb(db))


@router.callback_query(F.data == "a_prew")
async def cb_a_prew(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.set_state(AdminStates.set_promo_reward)
    await cb.message.answer("أرسل مكافأة الانضمام للقنوات الممولة (رقم أكبر من 0):", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.set_promo_reward)
async def msg_a_prew(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ أرسل رقماً أكبر من 0.", reply_markup=admin_cancel_home_kb())
        return
    await db.set_setting("promo_reward_per_join", raw)
    await state.clear()
    await message.answer(f"✅ تم تحديث مكافأة الانضمام إلى {raw} نقطة.", reply_markup=await admin_kb(db))


@router.callback_query(F.data == "a_sup")
async def cb_a_sup(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.set_state(AdminStates.set_support)
    await cb.message.answer("أرسل يوزر أو معرف الدعم الفني الجديد (مثال: <code>@username</code>):", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.set_support)
async def msg_a_sup(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    val = (message.text or "").strip()
    if not val:
        await message.answer("⚠️ أرسل قيمة صحيحة.", reply_markup=admin_cancel_home_kb())
        return
    if not val.startswith("@") and re.fullmatch(r"[A-Za-z0-9_]{3,32}", val):
        val = f"@{val}"
    await db.set_setting("support_contact", val)
    await state.clear()
    await message.answer(f"✅ تم تحديث الدعم الفني إلى <b>{val}</b>.", reply_markup=await admin_kb(db))


@router.callback_query(F.data.startswith("a_users:"))
async def cb_a_users(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    page = int(cb.data.split(":")[1])
    users, total = await db.get_users_ranked_paginated(limit=20, offset=page * 20)
    lines = [
        f"{i + 1 + page * 20}. <b>{u['full_name']}</b> ({format_username_display(u.get('username'), 'بدون يوزر')}) — <b>{u['balance']}</b> ن | <b>{u.get('gems_balance', 0)}</b> 💎 — <code>{u['user_id']}</code>"
        for i, u in enumerate(users)
    ]
    nav = []
    if page > 0:
        nav.append(_btn("⬅️ السابق", callback_data=f"a_users:{page - 1}", style="primary"))
    if (page + 1) * 20 < total:
        nav.append(_btn("التالي ➡️", callback_data=f"a_users:{page + 1}", style="success"))
    rows = [nav] if nav else []
    rows.append([admin_home_btn()])
    await cb.message.answer(f"👥 <b>المستخدمون ({total})</b>\n\n" + ("\n".join(lines) or "لا يوجد."), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data == "a_find")
async def cb_a_find(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.set_state(AdminStates.search_uid)
    await cb.message.answer("أرسل User ID:", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.search_uid)
async def msg_a_find(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("⚠️ ID غير صالح.", reply_markup=admin_cancel_home_kb())
        return
    u = await db.get_user(int(raw))
    await state.clear()
    if not u:
        await message.answer("المستخدم غير موجود.", reply_markup=await admin_kb(db))
        return
    uname = format_username_display(u.get("username"), "غير متوفر")
    await message.answer(
        f"👤 <b>{u['full_name']}</b> ({uname}) | <code>{u['user_id']}</code>\n💰 النقاط: <b>{u['balance']}</b> | 💎 الجواهر: <b>{u.get('gems_balance', 0)}</b>",
        reply_markup=await admin_kb(db),
    )


@router.callback_query(F.data == "a_bcast")
async def cb_a_bcast(cb: CallbackQuery, state: FSMContext) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    await state.set_state(AdminStates.broadcast)
    await cb.message.answer("أرسل نص الإشعار الجماعي:", reply_markup=admin_cancel_home_kb())
    await cb.answer()


@router.message(AdminStates.broadcast)
async def msg_a_bcast(message: Message, state: FSMContext, db: Database) -> None:
    if not message.from_user or not _is_owner(message.from_user.id) or not message.bot:
        return
    txt = (message.text or "").strip()
    await state.clear()
    uids = await db.get_all_user_ids()
    sent = 0
    for uid in uids:
        try:
            await message.bot.send_message(uid, f"📣 <b>إشعار من الإدارة</b>\n\n{txt}")
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass
    await message.answer(f"✅ تم الإرسال إلى {sent} مستخدم.", reply_markup=await admin_kb(db))


@router.callback_query(F.data == "a_stats")
async def cb_a_stats(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    s = await db.get_stats()
    await cb.message.answer(
        f"📈 <b>الإحصائيات</b>\n\n"
        f"👥 المستخدمون: <b>{s['users']}</b> | الإحالات: <b>{s['referrals']}</b>\n"
        f"📂 الأقسام: <b>{s['sections']}</b> | المنتجات: <b>{s['products']}</b>\n"
        f"🛒 عروض سوق الأعضاء: <b>{s['member_listings']}</b>\n"
        f"📦 المخزون الجاهز: <b>{s['inventory']}</b> | 📺 تمويلات نشطة: <b>{s['active_promos']}</b>\n"
        f"✅ الطلبات المكتملة: <b>{s['completed_orders']}</b> | ⏳ المعلقة: <b>{s['pending_orders']}</b>\n"
        f"💎 إجمالي المبيعات: <b>{s['sales_points']}</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[admin_home_btn()]]),
    )
    await cb.answer()


@router.callback_query(F.data == "a_tog_st")
async def cb_a_tog_st(cb: CallbackQuery, db: Database) -> None:
    if not cb.from_user or not _is_owner(cb.from_user.id):
        return
    cur = await db.is_store_enabled()
    await db.set_setting("store_enabled", "0" if cur else "1")
    await cb.message.edit_reply_markup(reply_markup=await admin_kb(db))
    await cb.answer("تم تحديث حالة المتجر.")


async def main() -> None:
    db = Database(DB_PATH)
    await db.init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    logger.info("Starting Point Market Bot...")
    await dp.start_polling(
        bot,
        db=db,
        allowed_updates=["message", "callback_query", "chat_member", "my_chat_member"],
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot stopped.")
