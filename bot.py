import asyncio
import html
import logging
import os
import re
import secrets
import sqlite3
import time
from typing import Any, Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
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
)
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

# ==============================================================================
# إعدادات البوت الأساسية (يمكن تعديلها مباشرة أو عبر متغيرات البيئة)
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9234002930:AAGkbgfpe-1tZrw-nUTEB1d-nWx0KTwHZXw")
OWNER_ID = int(os.getenv("OWNER_ID", "9130883516"))
DB_PATH = os.getenv("DB_PATH", "nova_roulette.db")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("NOVA_ROULETTE")

# ==============================================================================
# ثوابت التحقق البشري والمدد الزمنية والقوائم
# ==============================================================================
FRUIT_POOL: list[tuple[str, str]] = [
    ("apple", "🍎 تفاحة"),
    ("banana", "🍌 موز"),
    ("grapes", "🍇 عنب"),
    ("strawberry", "🍓 فراولة"),
    ("watermelon", "🍉 بطيخ"),
    ("pineapple", "🍍 أناناس"),
    ("peach", "🍑 خوخ"),
    ("cherries", "🍒 كرز"),
    ("kiwi", "🥝 كيوي"),
    ("orange", "🍊 برتقال"),
]

DURATION_OPTIONS: list[tuple[str, int]] = [
    ("30 دقيقة", 30 * 60),
    ("ساعة واحدة", 60 * 60),
    ("3 ساعات", 3 * 60 * 60),
    ("6 ساعات", 6 * 60 * 60),
    ("8 ساعات", 8 * 60 * 60),
    ("12 ساعة", 12 * 60 * 60),
    ("24 ساعة", 24 * 60 * 60),
]

MAX_VERIFY_ATTEMPTS = 3
RATE_LIMIT_SECONDS = 0.85
VOTE_FLUSH_DELAY = 2.0


def now_ts() -> int:
    return int(time.time())


def format_duration_ar(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} ثانية"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} دقيقة"
    hours = minutes // 60
    rem_min = minutes % 60
    if rem_min == 0:
        return f"{hours} ساعة"
    return f"{hours} ساعة و {rem_min} دقيقة"


def format_comp_code(num: int) -> str:
    return f"{num:03d}"


def e(text: Optional[str]) -> str:
    return html.escape(text or "")


def clickable_user_link(user_id: int, display_name: str) -> str:
    safe_name = e(display_name or f"مستخدم {user_id}")
    return f'<a href="tg://user?id={user_id}">{safe_name}</a>'


def format_user_identity(
    user_id: int,
    display_name: str,
    username: Optional[str] = None,
) -> str:
    uname_part = f"@{username.lstrip('@')}" if username else "غير متوفر"
    return (
        f"👤 <b>الاسم:</b> {clickable_user_link(user_id, display_name)}\n"
        f"🆔 <b>الأيدي:</b> <code>{user_id}</code>\n"
        f"🔗 <b>اليوزر:</b> {e(uname_part)}"
    )


def normalize_channel_input(raw: str) -> tuple[str, str, Optional[str]]:
    val = raw.strip()
    if val.startswith("https://t.me/"):
        slug = val.replace("https://t.me/", "", 1).split("/")[0].split("?")[0].strip()
        if slug and not slug.startswith("+"):
            uname = f"@{slug}"
            return uname, uname, f"https://t.me/{slug}"
        return val, val, val
    if val.startswith("http://t.me/"):
        slug = val.replace("http://t.me/", "", 1).split("/")[0].split("?")[0].strip()
        if slug:
            uname = f"@{slug}"
            return uname, uname, f"https://t.me/{slug}"
    if val.startswith("@"):
        slug = val[1:].strip()
        return f"@{slug}", f"@{slug}", f"https://t.me/{slug}"
    return val, val, None


def build_channel_url(chat_ref: str, invite_link: Optional[str]) -> Optional[str]:
    if invite_link and (invite_link.startswith("https://") or invite_link.startswith("http://")):
        return invite_link
    ref = chat_ref.strip()
    if ref.startswith("@"):
        return f"https://t.me/{ref[1:]}"
    if ref.startswith("https://t.me/"):
        return ref
    return None


def colored_btn(
    text: str,
    style: str = "primary",
    callback_data: Optional[str] = None,
    url: Optional[str] = None,
) -> InlineKeyboardButton:
    kwargs: dict[str, Any] = {"text": text}
    if url:
        kwargs["url"] = url
    elif callback_data is not None:
        kwargs["callback_data"] = callback_data

    try:
        return InlineKeyboardButton(style=style, **kwargs)  # type: ignore[call-arg]
    except TypeError:
        return InlineKeyboardButton(**kwargs)


# ==============================================================================
# حالات FSM للمحادثات المنظمة
# ==============================================================================
class CreateCompStates(StatesGroup):
    title = State()
    description = State()
    media = State()
    pub_channel = State()
    duration = State()
    custom_duration = State()
    winners_count = State()
    winner_announce_mode = State()
    vote_mode = State()
    max_participants = State()
    preview = State()


class CreateRouletteStates(StatesGroup):
    title = State()
    description = State()
    media = State()
    prize = State()
    pub_channel = State()
    duration = State()
    custom_duration = State()
    winners_count = State()
    allow_repeat_winner = State()
    max_participants = State()
    preview = State()


class AdminActionStates(StatesGroup):
    add_channel_ref = State()
    add_group_ref = State()
    add_admin_id = State()
    ban_user_id = State()
    ban_reason = State()
    unban_user_id = State()
    extend_comp_minutes = State()
    shorten_comp_minutes = State()
    edit_comp_title = State()
    edit_comp_desc = State()
    extend_roulette_minutes = State()
    reroll_roulette_reason = State()
    broadcast_msg = State()


# ==============================================================================
# طبقة قاعدة البيانات SQLite الاحترافية مع معاملات آمنة وترحيل تلقائي
# ==============================================================================
class DatabaseManager:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._conn: Optional[sqlite3.Connection] = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        async with self._lock:
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._create_schema()
            self._migrate_schema()
            self._seed_defaults()
            self._conn.commit()

    def _ensure_column(self, table: str, column: str, col_def: str) -> None:
        assert self._conn is not None
        cur = self._conn.cursor()
        cur.execute(f"PRAGMA table_info({table})")
        existing = {row[1] for row in cur.fetchall()}
        if column not in existing:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")

    def _migrate_schema(self) -> None:
        self._ensure_column("competition_participants", "username", "TEXT")
        self._ensure_column("competition_participants", "post_msg_id", "INTEGER")
        self._ensure_column("competition_participants", "votes_count", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("competition_participants", "is_disqualified", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("roulette_participants", "username", "TEXT")
        self._ensure_column("roulette_participants", "is_excluded", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("roulette_winners", "username", "TEXT")
        self._ensure_column("competitions", "winner_announce_mode", "TEXT NOT NULL DEFAULT 'auto'")

    def _create_schema(self) -> None:
        assert self._conn is not None
        cur = self._conn.cursor()

        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                is_banned INTEGER NOT NULL DEFAULT 0,
                verified_human INTEGER NOT NULL DEFAULT 0,
                last_verified_at INTEGER,
                created_at INTEGER NOT NULL,
                last_seen_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                role TEXT NOT NULL DEFAULT 'moderator',
                can_manage_competitions INTEGER NOT NULL DEFAULT 1,
                can_manage_roulettes INTEGER NOT NULL DEFAULT 1,
                can_manage_channels INTEGER NOT NULL DEFAULT 1,
                can_manage_votes INTEGER NOT NULL DEFAULT 1,
                can_ban_users INTEGER NOT NULL DEFAULT 1,
                added_by INTEGER,
                created_at INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS banned_users (
                user_id INTEGER PRIMARY KEY,
                reason TEXT,
                banned_by INTEGER,
                banned_at INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS required_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                invite_link TEXT,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS required_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                invite_link TEXT,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS competitions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                media_type TEXT,
                media_file_id TEXT,
                pub_channel TEXT NOT NULL,
                announcement_msg_id INTEGER,
                duration_seconds INTEGER NOT NULL,
                started_at INTEGER,
                ends_at INTEGER,
                winners_count INTEGER NOT NULL DEFAULT 1,
                winner_announce_mode TEXT NOT NULL DEFAULT 'auto',
                max_participants INTEGER,
                require_force_sub INTEGER NOT NULL DEFAULT 1,
                require_captcha INTEGER NOT NULL DEFAULT 1,
                allow_vote_change INTEGER NOT NULL DEFAULT 0,
                recheck_sub_on_vote INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'draft',
                created_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                results_announced INTEGER NOT NULL DEFAULT 0,
                winners_summary TEXT
            );

            CREATE TABLE IF NOT EXISTS competition_participants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                competition_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                contestant_number INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                username TEXT,
                post_msg_id INTEGER,
                votes_count INTEGER NOT NULL DEFAULT 0,
                is_disqualified INTEGER NOT NULL DEFAULT 0,
                joined_at INTEGER NOT NULL,
                UNIQUE(competition_id, user_id),
                UNIQUE(competition_id, contestant_number),
                FOREIGN KEY (competition_id) REFERENCES competitions(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS votes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                competition_id INTEGER NOT NULL,
                voter_user_id INTEGER NOT NULL,
                participant_id INTEGER NOT NULL,
                is_valid INTEGER NOT NULL DEFAULT 1,
                voted_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                UNIQUE(competition_id, voter_user_id),
                FOREIGN KEY (competition_id) REFERENCES competitions(id) ON DELETE CASCADE,
                FOREIGN KEY (voter_user_id) REFERENCES users(user_id) ON DELETE CASCADE,
                FOREIGN KEY (participant_id) REFERENCES competition_participants(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS vote_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                competition_id INTEGER NOT NULL,
                voter_user_id INTEGER NOT NULL,
                participant_id INTEGER,
                action TEXT NOT NULL,
                details TEXT,
                actor_user_id INTEGER,
                created_at INTEGER NOT NULL,
                FOREIGN KEY (competition_id) REFERENCES competitions(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS roulettes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                prize_text TEXT NOT NULL,
                media_type TEXT,
                media_file_id TEXT,
                pub_channel TEXT NOT NULL,
                announcement_msg_id INTEGER,
                duration_seconds INTEGER NOT NULL,
                started_at INTEGER,
                ends_at INTEGER,
                winners_count INTEGER NOT NULL DEFAULT 1,
                max_participants INTEGER,
                draw_method TEXT NOT NULL DEFAULT 'auto',
                allow_repeat_winner INTEGER NOT NULL DEFAULT 0,
                require_force_sub INTEGER NOT NULL DEFAULT 1,
                require_captcha INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'draft',
                created_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                results_announced INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS roulette_participants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                roulette_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                username TEXT,
                is_excluded INTEGER NOT NULL DEFAULT 0,
                joined_at INTEGER NOT NULL,
                UNIQUE(roulette_id, user_id),
                FOREIGN KEY (roulette_id) REFERENCES roulettes(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS roulette_winners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                roulette_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                username TEXT,
                rank_order INTEGER NOT NULL,
                draw_method TEXT NOT NULL,
                round_number INTEGER NOT NULL DEFAULT 1,
                reason TEXT,
                won_at INTEGER NOT NULL,
                FOREIGN KEY (roulette_id) REFERENCES roulettes(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS verification_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                purpose TEXT NOT NULL,
                target_id INTEGER,
                extra_id INTEGER,
                expected_fruit TEXT NOT NULL,
                attempts_used INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS scheduled_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_type TEXT NOT NULL,
                ref_id INTEGER NOT NULL,
                run_at INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                updated_at INTEGER NOT NULL,
                UNIQUE(task_type, ref_id)
            );

            CREATE TABLE IF NOT EXISTS admin_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                target_type TEXT,
                target_id TEXT,
                details TEXT,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_comp_status_ends ON competitions(status, ends_at);
            CREATE INDEX IF NOT EXISTS idx_comp_creator ON competitions(created_by, status);
            CREATE INDEX IF NOT EXISTS idx_comp_part_comp ON competition_participants(competition_id, is_disqualified);
            CREATE INDEX IF NOT EXISTS idx_votes_comp_part ON votes(competition_id, participant_id, is_valid);
            CREATE INDEX IF NOT EXISTS idx_roul_status_ends ON roulettes(status, ends_at);
            CREATE INDEX IF NOT EXISTS idx_roul_creator ON roulettes(created_by, status);
            CREATE INDEX IF NOT EXISTS idx_roul_part_roul ON roulette_participants(roulette_id, is_excluded);
            CREATE INDEX IF NOT EXISTS idx_sched_due ON scheduled_tasks(status, run_at);
            CREATE INDEX IF NOT EXISTS idx_verif_user ON verification_sessions(user_id, status);
            """
        )

    def _seed_defaults(self) -> None:
        assert self._conn is not None
        ts = now_ts()
        defaults = {
            "maintenance_mode": "0",
            "global_force_sub": "1",
            "global_captcha": "1",
            "welcome_note": "مرحباً بك في NOVA ROULETTE 🎡 منصة عامة لإنشاء وإدارة المسابقات والسحوبات العشوائية لقنواتك ومجموعاتك.",
        }
        for k, v in defaults.items():
            self._conn.execute(
                "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                (k, v, ts),
            )
        self._conn.execute(
            "UPDATE settings SET value = '1', updated_at = ? WHERE key = 'global_force_sub'",
            (ts,),
        )
        self._conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, username, first_name, last_name, created_at, last_seen_at)
            VALUES (?, 'owner', 'مالك البوت', '', ?, ?)
            """,
            (OWNER_ID, ts, ts),
        )
        self._conn.execute(
            """
            INSERT OR IGNORE INTO admins (
                user_id, role, can_manage_competitions, can_manage_roulettes,
                can_manage_channels, can_manage_votes, can_ban_users, added_by, created_at
            ) VALUES (?, 'owner', 1, 1, 1, 1, 1, ?, ?)
            """,
            (OWNER_ID, OWNER_ID, ts),
        )

    async def execute_write(self, query: str, params: tuple[Any, ...] = ()) -> int:
        async with self._lock:
            assert self._conn is not None
            with self._conn:
                cur = self._conn.execute(query, params)
                return cur.lastrowid or 0

    async def fetch_one(self, query: str, params: tuple[Any, ...] = ()) -> Optional[sqlite3.Row]:
        async with self._lock:
            assert self._conn is not None
            cur = self._conn.execute(query, params)
            return cur.fetchone()

    async def fetch_all(self, query: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        async with self._lock:
            assert self._conn is not None
            cur = self._conn.execute(query, params)
            return cur.fetchall()

    async def get_setting(self, key: str, default: str = "") -> str:
        row = await self.fetch_one("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        await self.execute_write(
            """
            INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, now_ts()),
        )

    async def log_admin(
        self,
        actor_id: int,
        action: str,
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
        details: Optional[str] = None,
    ) -> None:
        await self.execute_write(
            """
            INSERT INTO admin_logs (actor_id, action, target_type, target_id, details, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (actor_id, action, target_type, str(target_id) if target_id is not None else None, details, now_ts()),
        )

    async def upsert_user(
        self,
        user_id: int,
        username: Optional[str],
        first_name: Optional[str],
        last_name: Optional[str],
    ) -> sqlite3.Row:
        ts = now_ts()
        async with self._lock:
            assert self._conn is not None
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO users (user_id, username, first_name, last_name, created_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, users.username),
                        first_name = COALESCE(excluded.first_name, users.first_name),
                        last_name = COALESCE(excluded.last_name, users.last_name),
                        last_seen_at = excluded.last_seen_at
                    """,
                    (user_id, username, first_name or "", last_name or "", ts, ts),
                )
                row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                assert row is not None
                return row

    async def get_admin_row(self, user_id: int) -> Optional[sqlite3.Row]:
        if user_id == OWNER_ID:
            return {
                "user_id": OWNER_ID,
                "role": "owner",
                "can_manage_competitions": 1,
                "can_manage_roulettes": 1,
                "can_manage_channels": 1,
                "can_manage_votes": 1,
                "can_ban_users": 1,
            }  # type: ignore[return-value]
        return await self.fetch_one("SELECT * FROM admins WHERE user_id = ?", (user_id,))

    async def is_bot_owner_or_admin(self, user_id: int) -> bool:
        if user_id == OWNER_ID:
            return True
        row = await self.fetch_one("SELECT 1 FROM admins WHERE user_id = ?", (user_id,))
        return row is not None

    async def can_manage_competition(self, user_id: int, comp_row: sqlite3.Row) -> bool:
        if user_id == OWNER_ID or int(comp_row["created_by"]) == user_id:
            return True
        adm = await self.get_admin_row(user_id)
        return bool(adm and adm["can_manage_competitions"])

    async def can_manage_roulette(self, user_id: int, roul_row: sqlite3.Row) -> bool:
        if user_id == OWNER_ID or int(roul_row["created_by"]) == user_id:
            return True
        adm = await self.get_admin_row(user_id)
        return bool(adm and adm["can_manage_roulettes"])

    async def can_announce_comp_winner(self, user_id: int, comp_row: sqlite3.Row) -> bool:
        return user_id == OWNER_ID or int(comp_row["created_by"]) == user_id

    async def is_banned(self, user_id: int) -> Optional[sqlite3.Row]:
        if user_id == OWNER_ID:
            return None
        row = await self.fetch_one("SELECT * FROM banned_users WHERE user_id = ?", (user_id,))
        if row:
            return row
        u = await self.fetch_one("SELECT is_banned FROM users WHERE user_id = ?", (user_id,))
        if u and u["is_banned"]:
            return {"user_id": user_id, "reason": "محظور من الإدارة"}  # type: ignore[return-value]
        return None

    async def ban_user(self, target_id: int, actor_id: int, reason: str) -> tuple[bool, str]:
        if target_id == OWNER_ID:
            return False, "لا يمكن حظر مالك البوت الأساسي."
        ts = now_ts()
        async with self._lock:
            assert self._conn is not None
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO users (user_id, username, first_name, last_name, created_at, last_seen_at)
                    VALUES (?, '', 'مستخدم', '', ?, ?)
                    """,
                    (target_id, ts, ts),
                )
                self._conn.execute("UPDATE users SET is_banned = 1 WHERE user_id = ?", (target_id,))
                self._conn.execute(
                    """
                    INSERT INTO banned_users (user_id, reason, banned_by, banned_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        reason = excluded.reason,
                        banned_by = excluded.banned_by,
                        banned_at = excluded.banned_at
                    """,
                    (target_id, reason, actor_id, ts),
                )
                self._conn.execute(
                    """
                    INSERT INTO admin_logs (actor_id, action, target_type, target_id, details, created_at)
                    VALUES (?, 'ban_user', 'user', ?, ?, ?)
                    """,
                    (actor_id, str(target_id), reason, ts),
                )
        return True, "تم حظر المستخدم بنجاح."

    async def unban_user(self, target_id: int, actor_id: int) -> tuple[bool, str]:
        ts = now_ts()
        async with self._lock:
            assert self._conn is not None
            with self._conn:
                self._conn.execute("UPDATE users SET is_banned = 0 WHERE user_id = ?", (target_id,))
                self._conn.execute("DELETE FROM banned_users WHERE user_id = ?", (target_id,))
                self._conn.execute(
                    """
                    INSERT INTO admin_logs (actor_id, action, target_type, target_id, details, created_at)
                    VALUES (?, 'unban_user', 'user', ?, 'إلغاء الحظر', ?)
                    """,
                    (actor_id, str(target_id), ts),
                )
        return True, "تم إلغاء حظر المستخدم بنجاح."

    async def register_competition_participant(
        self,
        competition_id: int,
        user_id: int,
        display_name: str,
        username: Optional[str] = None,
    ) -> tuple[str, Optional[sqlite3.Row]]:
        ts = now_ts()
        clean_uname = username.lstrip("@") if username else None
        async with self._lock:
            assert self._conn is not None
            with self._conn:
                comp = self._conn.execute(
                    "SELECT * FROM competitions WHERE id = ?", (competition_id,)
                ).fetchone()
                if not comp or comp["status"] != "active":
                    return "not_active", None
                if comp["ends_at"] and ts >= comp["ends_at"]:
                    return "not_active", None

                existing = self._conn.execute(
                    "SELECT * FROM competition_participants WHERE competition_id = ? AND user_id = ?",
                    (competition_id, user_id),
                ).fetchone()
                if existing:
                    return "already_joined", existing

                count_row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM competition_participants WHERE competition_id = ? AND is_disqualified = 0",
                    (competition_id,),
                ).fetchone()
                current_cnt = count_row["cnt"] if count_row else 0
                if comp["max_participants"] is not None and current_cnt >= comp["max_participants"]:
                    return "full", None

                next_num_row = self._conn.execute(
                    "SELECT COALESCE(MAX(contestant_number), 0) + 1 AS next_num FROM competition_participants WHERE competition_id = ?",
                    (competition_id,),
                ).fetchone()
                next_num = int(next_num_row["next_num"]) if next_num_row else 1

                self._conn.execute(
                    """
                    INSERT INTO competition_participants (
                        competition_id, user_id, contestant_number, display_name, username,
                        votes_count, is_disqualified, joined_at
                    ) VALUES (?, ?, ?, ?, ?, 0, 0, ?)
                    """,
                    (competition_id, user_id, next_num, display_name, clean_uname, ts),
                )
                row = self._conn.execute(
                    "SELECT * FROM competition_participants WHERE competition_id = ? AND user_id = ?",
                    (competition_id, user_id),
                ).fetchone()
                return "joined", row

    async def cast_vote_atomic(
        self,
        competition_id: int,
        voter_user_id: int,
        participant_id: int,
    ) -> dict[str, Any]:
        ts = now_ts()
        async with self._lock:
            assert self._conn is not None
            with self._conn:
                comp = self._conn.execute(
                    "SELECT * FROM competitions WHERE id = ?", (competition_id,)
                ).fetchone()
                if not comp or comp["status"] != "active":
                    return {"ok": False, "code": "comp_closed", "msg": "المسابقة مغلقة أو منتهية ولا تقبل أصواتاً حالياً."}
                if comp["ends_at"] and ts >= comp["ends_at"]:
                    return {"ok": False, "code": "comp_expired", "msg": "انتهى وقت المسابقة وتم إيقاف التصويت."}

                part = self._conn.execute(
                    """
                    SELECT * FROM competition_participants
                    WHERE id = ? AND competition_id = ? AND is_disqualified = 0
                    """,
                    (participant_id, competition_id),
                ).fetchone()
                if not part:
                    return {"ok": False, "code": "invalid_part", "msg": "المتسابق غير موجود أو مستبعد من المسابقة."}

                existing_vote = self._conn.execute(
                    "SELECT * FROM votes WHERE competition_id = ? AND voter_user_id = ?",
                    (competition_id, voter_user_id),
                ).fetchone()

                affected_part_ids: set[int] = set()

                if existing_vote:
                    if existing_vote["is_valid"] == 0:
                        return {
                            "ok": False,
                            "code": "vote_revoked",
                            "msg": "تم إلغاء صوتك السابق في هذه المسابقة بواسطة الإدارة.",
                        }
                    if existing_vote["participant_id"] == participant_id:
                        return {
                            "ok": False,
                            "code": "already_voted_same",
                            "msg": f"لقد صوّت بالفعل للمتسابق #{format_comp_code(part['contestant_number'])} ({part['display_name']}).",
                        }
                    if not comp["allow_vote_change"]:
                        old_part = self._conn.execute(
                            "SELECT contestant_number, display_name FROM competition_participants WHERE id = ?",
                            (existing_vote["participant_id"],),
                        ).fetchone()
                        old_label = (
                            f"#{format_comp_code(old_part['contestant_number'])} ({old_part['display_name']})"
                            if old_part
                            else "متسابق آخر"
                        )
                        return {
                            "ok": False,
                            "code": "change_forbidden",
                            "msg": f"لا يمكن تغيير الصوت بعد اعتماده. صوتك مسجل مسبقاً لصالح {old_label}.",
                        }

                    old_pid = existing_vote["participant_id"]
                    self._conn.execute(
                        "UPDATE votes SET participant_id = ?, updated_at = ? WHERE id = ?",
                        (participant_id, ts, existing_vote["id"]),
                    )
                    self._conn.execute(
                        """
                        INSERT INTO vote_logs (competition_id, voter_user_id, participant_id, action, details, actor_user_id, created_at)
                        VALUES (?, ?, ?, 'changed', ?, ?, ?)
                        """,
                        (
                            competition_id,
                            voter_user_id,
                            participant_id,
                            f"تغيير الصوت من participant_id={old_pid} إلى participant_id={participant_id}",
                            voter_user_id,
                            ts,
                        ),
                    )
                    affected_part_ids.add(old_pid)
                    affected_part_ids.add(participant_id)
                else:
                    self._conn.execute(
                        """
                        INSERT INTO votes (competition_id, voter_user_id, participant_id, is_valid, voted_at, updated_at)
                        VALUES (?, ?, ?, 1, ?, ?)
                        """,
                        (competition_id, voter_user_id, participant_id, ts, ts),
                    )
                    self._conn.execute(
                        """
                        INSERT INTO vote_logs (competition_id, voter_user_id, participant_id, action, details, actor_user_id, created_at)
                        VALUES (?, ?, ?, 'cast', 'تسجيل صوت جديد', ?, ?)
                        """,
                        (competition_id, voter_user_id, participant_id, voter_user_id, ts),
                    )
                    affected_part_ids.add(participant_id)

                for pid in affected_part_ids:
                    cnt_row = self._conn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM votes
                        WHERE competition_id = ? AND participant_id = ? AND is_valid = 1
                        """,
                        (competition_id, pid),
                    ).fetchone()
                    new_cnt = int(cnt_row["cnt"]) if cnt_row else 0
                    self._conn.execute(
                        "UPDATE competition_participants SET votes_count = ? WHERE id = ?",
                        (new_cnt, pid),
                    )

                updated_part = self._conn.execute(
                    "SELECT * FROM competition_participants WHERE id = ?", (participant_id,)
                ).fetchone()

                return {
                    "ok": True,
                    "code": "recorded",
                    "msg": f"تم اعتماد صوتك بنجاح لصالح المتسابق {part['display_name']} (#{format_comp_code(part['contestant_number'])})!",
                    "participant": updated_part,
                    "affected_part_ids": list(affected_part_ids),
                    "changed": existing_vote is not None,
                }

    async def admin_delete_vote(self, vote_id: int, actor_id: int) -> tuple[bool, str, Optional[int], Optional[int]]:
        ts = now_ts()
        async with self._lock:
            assert self._conn is not None
            with self._conn:
                vote = self._conn.execute("SELECT * FROM votes WHERE id = ?", (vote_id,)).fetchone()
                if not vote:
                    return False, "الصوت غير موجود.", None, None
                comp_id = vote["competition_id"]
                pid = vote["participant_id"]
                voter_id = vote["voter_user_id"]
                self._conn.execute("DELETE FROM votes WHERE id = ?", (vote_id,))
                cnt_row = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM votes
                    WHERE competition_id = ? AND participant_id = ? AND is_valid = 1
                    """,
                    (comp_id, pid),
                ).fetchone()
                new_cnt = int(cnt_row["cnt"]) if cnt_row else 0
                self._conn.execute(
                    "UPDATE competition_participants SET votes_count = ? WHERE id = ?",
                    (new_cnt, pid),
                )
                self._conn.execute(
                    """
                    INSERT INTO vote_logs (competition_id, voter_user_id, participant_id, action, details, actor_user_id, created_at)
                    VALUES (?, ?, ?, 'removed_by_admin', ?, ?, ?)
                    """,
                    (comp_id, voter_id, pid, f"حذف الصوت بواسطة {actor_id}", actor_id, ts),
                )
                self._conn.execute(
                    """
                    INSERT INTO admin_logs (actor_id, action, target_type, target_id, details, created_at)
                    VALUES (?, 'delete_vote', 'vote', ?, ?, ?)
                    """,
                    (actor_id, str(vote_id), f"حذف صوت المصوت {voter_id} في مسابقة {comp_id}", ts),
                )
                return True, "تم حذف الصوت وتحديث العداد وتسجيل العملية.", comp_id, pid

    async def register_roulette_participant(
        self,
        roulette_id: int,
        user_id: int,
        display_name: str,
        username: Optional[str] = None,
    ) -> tuple[str, Optional[sqlite3.Row]]:
        ts = now_ts()
        clean_uname = username.lstrip("@") if username else None
        async with self._lock:
            assert self._conn is not None
            with self._conn:
                roul = self._conn.execute("SELECT * FROM roulettes WHERE id = ?", (roulette_id,)).fetchone()
                if not roul or roul["status"] != "active":
                    return "not_active", None
                if roul["ends_at"] and ts >= roul["ends_at"]:
                    return "not_active", None

                existing = self._conn.execute(
                    "SELECT * FROM roulette_participants WHERE roulette_id = ? AND user_id = ?",
                    (roulette_id, user_id),
                ).fetchone()
                if existing:
                    if existing["is_excluded"]:
                        return "excluded", existing
                    return "already_joined", existing

                cnt_row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM roulette_participants WHERE roulette_id = ? AND is_excluded = 0",
                    (roulette_id,),
                ).fetchone()
                current_cnt = int(cnt_row["cnt"]) if cnt_row else 0
                if roul["max_participants"] is not None and current_cnt >= roul["max_participants"]:
                    return "full", None

                self._conn.execute(
                    """
                    INSERT INTO roulette_participants (roulette_id, user_id, display_name, username, is_excluded, joined_at)
                    VALUES (?, ?, ?, ?, 0, ?)
                    """,
                    (roulette_id, user_id, display_name, clean_uname, ts),
                )
                row = self._conn.execute(
                    "SELECT * FROM roulette_participants WHERE roulette_id = ? AND user_id = ?",
                    (roulette_id, user_id),
                ).fetchone()
                return "joined", row

    async def delete_roulette_completely(self, roulette_id: int, actor_id: int) -> tuple[bool, str]:
        async with self._lock:
            assert self._conn is not None
            with self._conn:
                roul = self._conn.execute("SELECT id, title FROM roulettes WHERE id = ?", (roulette_id,)).fetchone()
                if not roul:
                    return False, "الروليت غير موجودة."
                title = roul["title"]
                self._conn.execute("DELETE FROM scheduled_tasks WHERE task_type = 'end_roulette' AND ref_id = ?", (roulette_id,))
                self._conn.execute("DELETE FROM roulette_winners WHERE roulette_id = ?", (roulette_id,))
                self._conn.execute("DELETE FROM roulette_participants WHERE roulette_id = ?", (roulette_id,))
                self._conn.execute("DELETE FROM roulettes WHERE id = ?", (roulette_id,))
                self._conn.execute(
                    """
                    INSERT INTO admin_logs (actor_id, action, target_type, target_id, details, created_at)
                    VALUES (?, 'delete_roulette', 'roulette', ?, ?, ?)
                    """,
                    (actor_id, str(roulette_id), f"حذف الروليت نهائياً: {title}", now_ts()),
                )
                return True, "تم حذف الروليت وجميع بياناتها بنجاح."

    async def upsert_scheduled_task(self, task_type: str, ref_id: int, run_at: int) -> None:
        ts = now_ts()
        await self.execute_write(
            """
            INSERT INTO scheduled_tasks (task_type, ref_id, run_at, status, attempts, last_error, updated_at)
            VALUES (?, ?, ?, 'pending', 0, NULL, ?)
            ON CONFLICT(task_type, ref_id) DO UPDATE SET
                run_at = excluded.run_at,
                status = 'pending',
                last_error = NULL,
                updated_at = excluded.updated_at
            """,
            (task_type, ref_id, run_at, ts),
        )

    async def cancel_scheduled_task(self, task_type: str, ref_id: int) -> None:
        await self.execute_write(
            "DELETE FROM scheduled_tasks WHERE task_type = ? AND ref_id = ?",
            (task_type, ref_id),
        )


db = DatabaseManager(DB_PATH)

# ==============================================================================
# خدمة التحقق من الاشتراك الإجباري والاختبار البشري وحماية المعدل
# ==============================================================================
_user_last_action: dict[int, float] = {}


def check_rate_limit(user_id: int) -> bool:
    if user_id == OWNER_ID:
        return True
    now_f = time.monotonic()
    prev = _user_last_action.get(user_id, 0.0)
    if now_f - prev < RATE_LIMIT_SECONDS:
        return False
    _user_last_action[user_id] = now_f
    return True


async def verify_bot_is_admin_in_channel(
    bot: Bot, chat_ref: str
) -> tuple[bool, str, Optional[str], str]:
    target: int | str
    s = chat_ref.strip()
    if s.lstrip("-").isdigit():
        target = int(s)
    else:
        target = s if s.startswith("@") else f"@{s}"

    try:
        chat = await bot.get_chat(target)
        me = await bot.get_me()
        member = await bot.get_chat_member(chat.id, me.id)
        chat_title = chat.title or chat.username or str(chat_ref)
        if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
            return (
                False,
                "البوت موجود في القناة/المجموعة لكنه ليس مشرفاً. يرجى رفعه كمشرف أولاً.",
                None,
                chat_title,
            )
        invite_link = chat.invite_link
        if not invite_link and chat.username:
            invite_link = f"https://t.me/{chat.username}"
        return True, "تم التحقق من صلاحيات البوت بنجاح.", invite_link, chat_title
    except TelegramForbiddenError:
        return False, "لا يملك البوت وصولاً إلى القناة/المجموعة. أضف البوت كمشرف أولاً.", None, str(chat_ref)
    except TelegramBadRequest as exc:
        return False, f"تعذر الوصول ({exc.message}). تأكد من المعرف أو إضافة البوت كمشرف.", None, str(chat_ref)
    except Exception as exc:
        logger.exception("Error checking bot admin in channel %s: %s", chat_ref, exc)
        return False, "حدث خطأ تقني أثناء التحقق من صلاحيات البوت.", None, str(chat_ref)


async def get_required_targets(bot: Bot) -> list[dict[str, Any]]:
    global_sub = await db.get_setting("global_force_sub", "1")
    if global_sub != "1":
        return []

    ch_rows = await db.fetch_all("SELECT * FROM required_channels WHERE is_active = 1 ORDER BY id ASC")
    gr_rows = await db.fetch_all("SELECT * FROM required_groups WHERE is_active = 1 ORDER BY id ASC")

    targets: list[dict[str, Any]] = []
    for r in ch_rows:
        url = build_channel_url(r["chat_id"], r["invite_link"])
        if not url:
            try:
                chat_obj = await bot.get_chat(int(r["chat_id"]) if r["chat_id"].lstrip("-").isdigit() else r["chat_id"])
                url = chat_obj.invite_link or (f"https://t.me/{chat_obj.username}" if chat_obj.username else None)
            except Exception:
                url = None
        targets.append(
            {
                "kind": "قناة",
                "chat_id": r["chat_id"],
                "title": r["title"],
                "url": url,
            }
        )
    for r in gr_rows:
        url = build_channel_url(r["chat_id"], r["invite_link"])
        if not url:
            try:
                chat_obj = await bot.get_chat(int(r["chat_id"]) if r["chat_id"].lstrip("-").isdigit() else r["chat_id"])
                url = chat_obj.invite_link or (f"https://t.me/{chat_obj.username}" if chat_obj.username else None)
            except Exception:
                url = None
        targets.append(
            {
                "kind": "مجموعة",
                "chat_id": r["chat_id"],
                "title": r["title"],
                "url": url,
            }
        )
    return targets


async def check_user_subscriptions(bot: Bot, user_id: int) -> tuple[bool, list[dict[str, Any]]]:
    targets = await get_required_targets(bot)
    if not targets:
        return True, []

    missing: list[dict[str, Any]] = []
    valid_statuses = {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.CREATOR,
    }
    if hasattr(ChatMemberStatus, "RESTRICTED"):
        valid_statuses.add(ChatMemberStatus.RESTRICTED)

    for item in targets:
        raw_id = item["chat_id"].strip()
        chat_target: int | str = int(raw_id) if raw_id.lstrip("-").isdigit() else (raw_id if raw_id.startswith("@") else f"@{raw_id}")
        try:
            member = await bot.get_chat_member(chat_target, user_id)
            is_member = member.status in valid_statuses
            if hasattr(ChatMemberStatus, "RESTRICTED") and member.status == ChatMemberStatus.RESTRICTED:
                is_member = bool(getattr(member, "is_member", False))
            if not is_member:
                missing.append(item)
        except Exception as exc:
            logger.warning("Subscription check failed for user=%s chat=%s: %s", user_id, chat_target, exc)
            missing.append(item)

    return len(missing) == 0, missing


# ==============================================================================
# لوحات المفاتيح والأزرار العربية (هوية زرقاء وخضراء)
# ==============================================================================
def main_reply_keyboard(is_bot_owner: bool = False) -> ReplyKeyboardMarkup:
    kb = ReplyKeyboardBuilder()
    kb.row(
        KeyboardButton(text="🏆 المسابقات"),
        KeyboardButton(text="🎡 الروليت"),
    )
    kb.row(
        KeyboardButton(text="➕ إنشاء مسابقة"),
        KeyboardButton(text="➕ إنشاء روليت"),
    )
    kb.row(
        KeyboardButton(text="📂 مسابقاتي وروليتاتي"),
        KeyboardButton(text="👤 حسابي"),
    )
    kb.row(
        KeyboardButton(text="📊 إحصائيات عامة"),
        KeyboardButton(text="ℹ️ المساعدة"),
    )
    if is_bot_owner:
        kb.row(KeyboardButton(text="🛠️ لوحة التحكم"))
    return kb.as_markup(resize_keyboard=True, input_field_placeholder="اختر من القائمة أو أرسل /start")


def owner_panel_keyboard(role: str = "owner") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🟢 إنشاء مسابقة", style="success", callback_data="adm:new_comp"),
        colored_btn("🔵 إنشاء روليت", style="primary", callback_data="adm:new_roul"),
    )
    b.row(
        colored_btn("🔵 كل المسابقات", style="primary", callback_data="adm:list_comps"),
        colored_btn("🔵 كل الروليت", style="primary", callback_data="adm:list_rouls"),
    )
    b.row(
        colored_btn("🟢 القنوات والمجموعات", style="success", callback_data="adm:channels"),
        colored_btn("🔵 إدارة المشرفين", style="primary", callback_data="adm:admins"),
    )
    b.row(
        colored_btn("🔵 إدارة المشاركين", style="primary", callback_data="adm:participants"),
        colored_btn("🔵 إدارة الأصوات", style="primary", callback_data="adm:votes"),
    )
    b.row(
        colored_btn("🔵 الفائزون السابقون", style="primary", callback_data="adm:past_winners"),
        colored_btn("🔵 الإحصائيات والتقارير", style="primary", callback_data="adm:stats"),
    )
    b.row(
        colored_btn("🔵 الحظر وإلغاء الحظر", style="primary", callback_data="adm:bans"),
        colored_btn("🔵 وضع الصيانة", style="primary", callback_data="adm:maintenance"),
    )
    b.row(
        colored_btn("🔵 إعدادات البوت", style="primary", callback_data="adm:settings"),
        colored_btn("🔵 سجل العمليات", style="primary", callback_data="adm:logs"),
    )
    if role == "owner":
        b.row(colored_btn("🟢 بث رسالة للمستخدمين", style="success", callback_data="adm:broadcast"))
    return b.as_markup()


def duration_picker_keyboard(prefix: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for i in range(0, len(DURATION_OPTIONS), 2):
        row_items = DURATION_OPTIONS[i : i + 2]
        btns = [
            colored_btn(f"🔵 {label}", style="primary", callback_data=f"{prefix}:dur:{secs}")
            for label, secs in row_items
        ]
        b.row(*btns)
    b.row(colored_btn("🟢 مدة مخصصة (بالدقائق)", style="success", callback_data=f"{prefix}:dur:custom"))
    b.row(colored_btn("🔵 إلغاء العملية", style="primary", callback_data="adm:cancel_wizard"))
    return b.as_markup()


def build_captcha_keyboard(session_id: int, options: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for i in range(0, len(options), 2):
        row_opts = options[i : i + 2]
        b.row(
            *[
                colored_btn(f"🔵 {label}", style="primary", callback_data=f"cap:{session_id}:{code}")
                for code, label in row_opts
            ]
        )
    return b.as_markup()


def build_subscriptions_keyboard(missing_targets: list[dict[str, Any]], check_cb: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for item in missing_targets:
        label = f"🔵 اشتراك في {item['kind']}: {item['title']}"
        if item.get("url"):
            b.row(colored_btn(label, style="primary", url=item["url"]))
        else:
            b.row(colored_btn(f"🔵 {item['kind']}: {item['title']} ({item['chat_id']})", style="primary", callback_data="noop"))
    b.row(colored_btn("🟢 تحقق من الاشتراك الآن", style="success", callback_data=check_cb))
    return b.as_markup()


def build_contestant_post_keyboard(
    bot_username: str,
    competition_id: int,
    contestant_number: int,
    votes_count: int = 0,
) -> InlineKeyboardMarkup:
    deep_url = f"https://t.me/{bot_username}?start=vote_{competition_id}_{contestant_number}"
    copy_url = f"https://t.me/{bot_username}?start=code_{competition_id}_{contestant_number}"
    b = InlineKeyboardBuilder()
    b.row(colored_btn(f"🤍 {votes_count}", style="primary", url=deep_url))
    b.row(colored_btn("📋 نسخ كود المتسابق", style="success", url=copy_url))
    return b.as_markup()


def format_contestant_post_text(
    comp_title: str,
    display_name: str,
    user_id: int,
    username: Optional[str],
    contestant_number: int,
    votes_count: int,
) -> str:
    return (
        f"<b>المتسابق : {clickable_user_link(user_id, display_name)}</b>\n"
        f"<b>الكود : <code>{format_comp_code(contestant_number)}</code></b>"
    )


def format_participants_counter_text(current_count: int, max_participants: Optional[int]) -> str:
    max_txt = str(max_participants) if max_participants is not None else "∞"
    return f"<blockquote>👥 <b>المشاركين: {current_count}/{max_txt}</b></blockquote>"


def build_roulette_channel_post_text(
    roul: sqlite3.Row,
    participants_count: int,
) -> str:
    max_p = roul["max_participants"]
    counter_quote = format_participants_counter_text(participants_count, int(max_p) if max_p is not None else None)
    return (
        f"🎡 <b>{e(roul['title'])}</b>\n\n"
        f"{e(roul['description'])}\n\n"
        f"🎁 الجائزة: <b>{e(roul['prize_text'])}</b>\n"
        f"🏅 عدد الفائزين: <b>{roul['winners_count']}</b>\n"
        f"⏳ المدة: <b>{format_duration_ar(int(roul['duration_seconds']))}</b>\n\n"
        f"{counter_quote}"
    )


def build_roulette_join_keyboard(bot_username: str, roulette_id: int) -> InlineKeyboardMarkup:
    join_url = f"https://t.me/{bot_username}?start=joinroul_{roulette_id}"
    kb = InlineKeyboardBuilder()
    kb.row(colored_btn("🟢 شارك في الروليت", style="success", url=join_url))
    return kb.as_markup()


def build_roulette_result_keyboard(bot_username: str, roulette_id: int) -> InlineKeyboardMarkup:
    create_url = f"https://t.me/{bot_username}?start=newroul"
    b = InlineKeyboardBuilder()
    b.row(colored_btn("↻ اختيار فائز آخر", style="primary", callback_data=f"rpub:reroll:{roulette_id}"))
    b.row(colored_btn("↻ لعب مره اخرى", style="success", url=create_url))
    return b.as_markup()


async def refresh_roulette_announcement_post(bot: Bot, roulette_id: int) -> None:
    roul = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (roulette_id,))
    if not roul or not roul["announcement_msg_id"]:
        return

    cnt_row = await db.fetch_one(
        "SELECT COUNT(*) AS cnt FROM roulette_participants WHERE roulette_id = ? AND is_excluded = 0",
        (roulette_id,),
    )
    participants_count = int(cnt_row["cnt"]) if cnt_row else 0

    try:
        me = await bot.get_me()
        bot_uname = me.username or ""
    except Exception:
        bot_uname = ""

    new_text = build_roulette_channel_post_text(roul, participants_count)
    kb = build_roulette_join_keyboard(bot_uname, roulette_id)
    target_chat: int | str = (
        int(roul["pub_channel"]) if str(roul["pub_channel"]).lstrip("-").isdigit() else str(roul["pub_channel"])
    )
    msg_id = int(roul["announcement_msg_id"])

    try:
        if roul["media_type"] in ("photo", "video") and roul["media_file_id"]:
            await bot.edit_message_caption(
                chat_id=target_chat,
                message_id=msg_id,
                caption=new_text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
        else:
            await bot.edit_message_text(
                chat_id=target_chat,
                message_id=msg_id,
                text=new_text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message.lower():
            logger.warning("Could not refresh roulette announcement %s: %s", roulette_id, exc.message)
    except Exception as exc:
        logger.warning("Error refreshing roulette announcement %s: %s", roulette_id, exc)


# ==============================================================================
# مُحدِّث منشورات المتسابقين المجمّع لتجنب ضغط Telegram API
# ==============================================================================
class PostUpdateBatcher:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._pending: dict[tuple[int, int], float] = {}
        self._task: Optional[asyncio.Task[None]] = None
        self._running = False

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self.flush_all()

    def schedule_update(self, competition_id: int, participant_id: int) -> None:
        self._pending[(competition_id, participant_id)] = time.monotonic() + VOTE_FLUSH_DELAY

    async def flush_all(self) -> None:
        keys = list(self._pending.keys())
        for key in keys:
            self._pending.pop(key, None)
            await self._apply_single(*key)

    async def _worker(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(1.0)
                now_m = time.monotonic()
                due = [k for k, run_at in self._pending.items() if run_at <= now_m]
                for key in due:
                    self._pending.pop(key, None)
                    await self._apply_single(*key)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("Error in PostUpdateBatcher worker: %s", exc)

    async def _apply_single(self, competition_id: int, participant_id: int) -> None:
        comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (competition_id,))
        part = await db.fetch_one(
            "SELECT * FROM competition_participants WHERE id = ? AND competition_id = ?",
            (participant_id, competition_id),
        )
        if not comp or not part or not part["post_msg_id"]:
            return

        cnt_row = await db.fetch_one(
            """
            SELECT COUNT(*) AS cnt FROM votes
            WHERE competition_id = ? AND participant_id = ? AND is_valid = 1
            """,
            (competition_id, participant_id),
        )
        real_votes = int(cnt_row["cnt"]) if cnt_row else int(part["votes_count"])
        await db.execute_write(
            "UPDATE competition_participants SET votes_count = ? WHERE id = ?",
            (real_votes, participant_id),
        )

        me = await self.bot.get_me()
        text = format_contestant_post_text(
            comp_title=comp["title"],
            display_name=part["display_name"],
            user_id=int(part["user_id"]),
            username=part["username"],
            contestant_number=int(part["contestant_number"]),
            votes_count=real_votes,
        )
        kb = build_contestant_post_keyboard(
            bot_username=me.username or "",
            competition_id=competition_id,
            contestant_number=int(part["contestant_number"]),
            votes_count=real_votes,
        )
        target_chat: int | str = (
            int(comp["pub_channel"])
            if str(comp["pub_channel"]).lstrip("-").isdigit()
            else str(comp["pub_channel"])
        )
        for attempt in range(3):
            try:
                await self.bot.edit_message_text(
                    chat_id=target_chat,
                    message_id=int(part["post_msg_id"]),
                    text=text,
                    reply_markup=kb,
                    parse_mode=ParseMode.HTML,
                )
                break
            except TelegramRetryAfter as exc:
                await asyncio.sleep(float(exc.retry_after) + 0.5)
            except TelegramBadRequest as exc:
                if "message is not modified" in exc.message.lower():
                    break
                logger.warning("Failed editing contestant post %s: %s", part["post_msg_id"], exc.message)
                break
            except Exception as exc:
                logger.warning("Retry %d editing contestant post: %s", attempt + 1, exc)
                await asyncio.sleep(1.0)


post_batcher: Optional[PostUpdateBatcher] = None

# ==============================================================================
# منطق إنهاء المسابقات والروليت وإعلان النتائج وكسر التعادل
# ==============================================================================
async def safe_send_channel_text(
    bot: Bot,
    pub_channel: str,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> Optional[int]:
    target: int | str = int(pub_channel) if str(pub_channel).lstrip("-").isdigit() else str(pub_channel)
    for attempt in range(3):
        try:
            msg = await bot.send_message(
                chat_id=target,
                text=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
            )
            return msg.message_id
        except TelegramRetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.5)
        except Exception as exc:
            logger.exception("Error sending message to channel %s (attempt %d): %s", pub_channel, attempt + 1, exc)
            await asyncio.sleep(1.5)
    return None


async def safe_send_user_text(
    bot: Bot,
    user_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    try:
        await bot.send_message(
            chat_id=user_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        logger.debug("Could not message user %s: %s", user_id, exc)


async def resolve_channel_display_name(bot: Bot, pub_channel: str) -> str:
    target: int | str = int(pub_channel) if str(pub_channel).lstrip("-").isdigit() else str(pub_channel)
    try:
        chat = await bot.get_chat(target)
        return chat.title or pub_channel
    except Exception:
        return pub_channel


def format_competition_winner_block(winner: dict[str, Any], rank: Optional[int] = None) -> str:
    uid = int(winner["user_id"])
    uname = f"@{str(winner['username']).lstrip('@')}" if winner.get("username") else None
    prefix = f"🥇 <b>الفائز #{rank}:</b> " if rank is not None else "🥇 <b>الفائز:</b> "
    user_line = f" | 🔗 {e(uname)}" if uname else ""
    return (
        f"{prefix}<b>{clickable_user_link(uid, winner['display_name'])}</b>{user_line}\n"
        f"🔢 الرقم: <code>{format_comp_code(int(winner['contestant_number']))}</code> | "
        f"❤️ الأصوات: <b>{winner['votes_count']}</b>"
    )


async def publish_competition_winners_to_channel(
    bot: Bot,
    comp: sqlite3.Row,
    winners: list[dict[str, Any]],
) -> None:
    if not winners:
        await safe_send_channel_text(
            bot,
            comp["pub_channel"],
            f"🏁 <b>انتهت مسابقة: {e(comp['title'])}</b>\n\nℹ️ لم يتم تسجيل فائزين مؤهلين.",
        )
        return

    lines = [f"🏆 <b>نتائج مسابقة: {e(comp['title'])}</b>\n"]
    for idx, w in enumerate(winners, start=1):
        lines.append(format_competition_winner_block(w, idx))
        lines.append("")
    lines.append("🎉 <b>ألف مبروك للفائزين!</b>")
    await safe_send_channel_text(bot, comp["pub_channel"], "\n".join(lines).strip())


async def finalize_competition(bot: Bot, competition_id: int, actor_id: Optional[int] = None) -> tuple[bool, str]:
    comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (competition_id,))
    if not comp:
        return False, "المسابقة غير موجودة."

    if comp["status"] == "ended" and comp["results_announced"] == 1:
        return True, "تم إنهاء المسابقة وإرسال التقرير مسبقاً."

    if post_batcher:
        await post_batcher.flush_all()

    ts = now_ts()
    await db.execute_write(
        """
        UPDATE competitions
        SET status = 'ended', ends_at = COALESCE(ends_at, ?), updated_at = ?
        WHERE id = ?
        """,
        (ts, ts, competition_id),
    )
    await db.cancel_scheduled_task("end_competition", competition_id)

    parts = await db.fetch_all(
        """
        SELECT cp.*,
               (SELECT COUNT(*) FROM votes v WHERE v.competition_id = cp.competition_id AND v.participant_id = cp.id AND v.is_valid = 1) AS real_votes
        FROM competition_participants cp
        WHERE cp.competition_id = ? AND cp.is_disqualified = 0
        ORDER BY real_votes DESC, cp.joined_at ASC, cp.id ASC
        """,
        (competition_id,),
    )

    for p in parts:
        await db.execute_write(
            "UPDATE competition_participants SET votes_count = ? WHERE id = ?",
            (int(p["real_votes"]), int(p["id"])),
        )

    winners_limit = max(1, int(comp["winners_count"]))
    selected_winners: list[dict[str, Any]] = []
    tie_break_notes: list[str] = []

    if parts:
        groups: list[list[dict[str, Any]]] = []
        for p in parts:
            d = dict(p)
            d["votes_count"] = int(p["real_votes"])
            if not groups or groups[-1][0]["votes_count"] != d["votes_count"]:
                groups.append([d])
            else:
                groups[-1].append(d)

        for grp in groups:
            if len(selected_winners) >= winners_limit:
                break
            remaining_slots = winners_limit - len(selected_winners)
            if len(grp) <= remaining_slots:
                selected_winners.extend(grp)
            else:
                pool = list(grp)
                picked: list[dict[str, Any]] = []
                while pool and len(picked) < remaining_slots:
                    idx = secrets.randbelow(len(pool))
                    picked.append(pool.pop(idx))
                selected_winners.extend(picked)
                names_tied = "، ".join(f"{x['display_name']} (#{format_comp_code(int(x['contestant_number']))})" for x in grp)
                names_won = "، ".join(f"{x['display_name']} (#{format_comp_code(int(x['contestant_number']))})" for x in picked)
                tie_break_notes.append(
                    f"تعادل برصيد {grp[0]['votes_count']} صوت بين ({names_tied}) وتم اختيار ({names_won}) بسحب عشوائي موثق."
                )

    summary_plain = " | ".join(
        f"{idx + 1}. {w['display_name']} [{w['user_id']}] ({w['votes_count']} صوت)"
        for idx, w in enumerate(selected_winners)
    ) or "لا يوجد فائزون"

    await db.execute_write(
        """
        UPDATE competitions
        SET results_announced = 1, winners_summary = ?, updated_at = ?
        WHERE id = ?
        """,
        (summary_plain, ts, competition_id),
    )

    announce_mode = comp["winner_announce_mode"] or "auto"
    total_votes_row = await db.fetch_one(
        "SELECT COUNT(*) AS cnt FROM votes WHERE competition_id = ? AND is_valid = 1",
        (competition_id,),
    )
    total_votes = int(total_votes_row["cnt"]) if total_votes_row else 0

    if announce_mode == "auto":
        await publish_competition_winners_to_channel(bot, comp, selected_winners)
        mode_note = "• تم إعلان الفائزين تلقائياً في القناة."
    else:
        mode_note = "• وضع الإعلان: <b>يدوي</b> — لم يُنشر الفائز في القناة تلقائياً؛ يمكنك اختيار وإعلان الفائز من لوحة المسابقة."

    report_lines = [
        "📋 <b>تقرير انتهاء المسابقة لصاحب المسابقة</b>",
        f"• المسابقة: <b>{e(comp['title'])}</b> (ID: <code>{competition_id}</code>)",
        f"• عدد المشاركين المؤهلين: <b>{len(parts)}</b>",
        f"• إجمالي الأصوات المحتسبة: <b>{total_votes}</b>",
        f"• المتصدرون حسب الأصوات: <b>{e(summary_plain)}</b>",
        mode_note,
    ]
    if tie_break_notes:
        report_lines.append("• <b>كسر التعادل:</b> " + e(" / ".join(tie_break_notes)))

    creator_id = int(comp["created_by"])
    report_text = "\n".join(report_lines)
    await safe_send_user_text(bot, creator_id, report_text)
    if OWNER_ID != creator_id:
        await safe_send_user_text(bot, OWNER_ID, report_text)

    await db.log_admin(
        actor_id or creator_id,
        "finalize_competition",
        "competition",
        str(competition_id),
        f"إنهاء المسابقة (الوضع: {announce_mode}): {summary_plain}",
    )
    return True, "تم إنهاء المسابقة بنجاح."


async def announce_specific_competition_winner(
    bot: Bot,
    competition_id: int,
    participant_id: int,
    actor_id: int,
) -> tuple[bool, str]:
    comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (competition_id,))
    if not comp:
        return False, "المسابقة غير موجودة."
    if not await db.can_announce_comp_winner(actor_id, comp):
        return False, "إعلان الفائز مخصص لصاحب المسابقة أو مالك البوت فقط."

    part = await db.fetch_one(
        "SELECT * FROM competition_participants WHERE id = ? AND competition_id = ?",
        (participant_id, competition_id),
    )
    if not part:
        return False, "تعذر العثور على المتسابق."

    uname_display = f"@{str(part['username']).lstrip('@')}" if part["username"] else None
    summary_text = f"الفائز المعتمد: {part['display_name']} [{part['user_id']}] ({part['votes_count']} صوت)"
    await db.execute_write(
        "UPDATE competitions SET winners_summary = ?, results_announced = 1, updated_at = ? WHERE id = ?",
        (summary_text, now_ts(), competition_id),
    )

    uname_line = f"🔗 <b>اليوزر:</b> {e(uname_display)}\n" if uname_display else ""
    msg_txt = (
        f"🏆 <b>إعلان الفائز في مسابقة: {e(comp['title'])}</b>\n\n"
        f"🥇 <b>الفائز:</b> <b>{clickable_user_link(int(part['user_id']), part['display_name'])}</b>\n"
        f"{uname_line}"
        f"🔢 <b>رقم المشارك:</b> <code>{format_comp_code(int(part['contestant_number']))}</code>\n"
        f"❤️ <b>الأصوات المسجلة:</b> <b>{part['votes_count']}</b>\n\n"
        "🎉 <b>ألف مبروك للفائز!</b>"
    )
    await safe_send_channel_text(bot, comp["pub_channel"], msg_txt)
    await db.log_admin(
        actor_id,
        "announce_winner_manual",
        "competition",
        str(competition_id),
        f"إعلان الفائز {part['display_name']} ({part['user_id']})",
    )
    return True, "تم نشر إعلان الفائز في القناة بنجاح."


def format_roulette_announcement_html(
    roul: sqlite3.Row,
    participants: list[dict[str, Any]],
    picked_winners: list[dict[str, Any]],
    channel_title: str,
    is_reroll: bool = False,
    reroll_reason: Optional[str] = None,
) -> str:
    header = "• تم اختيار الفائز 🥰" if not is_reroll else "• تم اختيار فائز آخر 🔄"
    winner_lines: list[str] = []
    for idx, w in enumerate(picked_winners, start=1):
        w_link = clickable_user_link(int(w["user_id"]), w["display_name"])
        if len(picked_winners) == 1:
            winner_lines.append(f"🥇 <b>الفائز : {w_link} 🏆</b>")
        else:
            winner_lines.append(f"🥇 <b>الفائز #{idx} : {w_link} 🏆</b>")

    winner_quote = "<blockquote>" + "\n".join(winner_lines) + "</blockquote>"

    part_lines = [f"🔹 <b>جميع المشاركين ({len(participants)}):</b>"]
    for idx, p in enumerate(participants, start=1):
        p_link = clickable_user_link(int(p["user_id"]), p["display_name"])
        part_lines.append(f"- ({idx}) : {p_link}")
    participants_quote = "<blockquote expandable>" + "\n".join(part_lines) + "</blockquote>"

    footer = f"• {e(roul['title'])} &gt; {e(channel_title)}"
    parts_out = [header, winner_quote, participants_quote]
    if is_reroll and reroll_reason:
        parts_out.append(f"📝 <b>السبب:</b> {e(reroll_reason)}")
    parts_out.append(footer)
    return "\n".join(parts_out)


async def run_roulette_draw(
    bot: Bot,
    roulette_id: int,
    actor_id: Optional[int] = None,
    is_reroll: bool = False,
    reroll_reason: Optional[str] = None,
    fallback_roul: Optional[dict[str, Any]] = None,
    fallback_participants: Optional[list[dict[str, Any]]] = None,
) -> tuple[bool, str]:
    try:
        roul = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (roulette_id,))
        if not roul and fallback_roul:
            roul = fallback_roul  # type: ignore[assignment]
        if not roul:
            return False, "الروليت غير موجودة أو تم حذفها بعد انتهاء السحب."

        ts = now_ts()
        if await db.fetch_one("SELECT id FROM roulettes WHERE id = ?", (roulette_id,)):
            await db.execute_write(
                """
                UPDATE roulettes
                SET status = 'ended', ends_at = COALESCE(ends_at, ?), updated_at = ?
                WHERE id = ?
                """,
                (ts, ts, roulette_id),
            )
            await db.cancel_scheduled_task("end_roulette", roulette_id)

        participants_rows = await db.fetch_all(
            """
            SELECT * FROM roulette_participants
            WHERE roulette_id = ? AND is_excluded = 0
            ORDER BY id ASC
            """,
            (roulette_id,),
        )
        participants = [dict(p) for p in participants_rows] if participants_rows else list(fallback_participants or [])

        if not participants:
            msg_empty = (
                f"🎡 <b>انتهى سحب الروليت: {e(roul['title'])}</b>\n\n"
                "ℹ️ لم يسجل أي مشارك مؤهل في هذا السحب."
            )
            await safe_send_channel_text(bot, roul["pub_channel"], msg_empty)
            if not is_reroll:
                await db.delete_roulette_completely(roulette_id, actor_id or int(roul["created_by"]))
            return True, "تم إنهاء الروليت وحذفها من البوت."

        winners_count = max(1, int(roul["winners_count"]))
        allow_repeat = bool(roul["allow_repeat_winner"])
        pool = list(participants)
        picked_winners: list[dict[str, Any]] = []

        if allow_repeat:
            for _ in range(winners_count):
                idx = secrets.randbelow(len(pool))
                picked_winners.append(pool[idx])
        else:
            actual_count = min(winners_count, len(pool))
            temp_pool = list(pool)
            for _ in range(actual_count):
                idx = secrets.randbelow(len(temp_pool))
                picked_winners.append(temp_pool.pop(idx))

        try:
            me = await bot.get_me()
            bot_uname = me.username or ""
        except Exception:
            bot_uname = ""

        channel_title = await resolve_channel_display_name(bot, roul["pub_channel"])
        final_text = format_roulette_announcement_html(
            roul=roul,
            participants=participants,
            picked_winners=picked_winners,
            channel_title=channel_title,
            is_reroll=is_reroll,
            reroll_reason=reroll_reason,
        )
        res_kb = build_roulette_result_keyboard(bot_uname, roulette_id)

        posted_id = await safe_send_channel_text(bot, roul["pub_channel"], final_text, reply_markup=res_kb)
        if not posted_id:
            logger.error("Failed publishing roulette %s result to channel %s", roulette_id, roul["pub_channel"])
            return False, "تعذر إرسال نتيجة الروليت إلى القناة."

        winners_names = "، ".join(f"{w['display_name']} [{w['user_id']}]" for w in picked_winners)
        creator_id = int(roul["created_by"])
        report_txt = f"🎡 <b>تقرير سحب الروليت</b>\n• العنوان: <b>{e(roul['title'])}</b>\n• الفائزون: <b>{e(winners_names)}</b>"
        await safe_send_user_text(bot, creator_id, report_txt)
        if OWNER_ID != creator_id:
            await safe_send_user_text(bot, OWNER_ID, report_txt)

        if not is_reroll:
            await db.delete_roulette_completely(roulette_id, actor_id or creator_id)
            return True, "تم إعلان الفائز وحذف الروليت من البوت."

        return True, "تم اختيار فائز آخر ونشر النتيجة بنجاح."
    except Exception as exc:
        logger.exception("Error in run_roulette_draw for roulette %s: %s", roulette_id, exc)
        return False, f"حدث خطأ أثناء إعلان الفائز: {exc}"


# ==============================================================================
# نظام المهام التلقائية المجدولة (Scheduler)
# ==============================================================================
class TaskScheduler:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._task: Optional[asyncio.Task[None]] = None
        self._running = False

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        await self.recover_after_restart()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def recover_after_restart(self) -> None:
        ts = now_ts()
        active_comps = await db.fetch_all("SELECT id, ends_at FROM competitions WHERE status = 'active'")
        for c in active_comps:
            ends_at = int(c["ends_at"] or (ts + 60))
            await db.upsert_scheduled_task("end_competition", int(c["id"]), ends_at)

        active_rouls = await db.fetch_all("SELECT id, ends_at FROM roulettes WHERE status = 'active'")
        for r in active_rouls:
            ends_at = int(r["ends_at"] or (ts + 60))
            await db.upsert_scheduled_task("end_roulette", int(r["id"]), ends_at)

        await db.execute_write(
            "UPDATE scheduled_tasks SET status = 'pending', updated_at = ? WHERE status = 'running'",
            (ts,),
        )

    async def _loop(self) -> None:
        while self._running:
            try:
                await self._tick()
                await asyncio.sleep(2.0)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("TaskScheduler tick error: %s", exc)
                await asyncio.sleep(4.0)

    async def _tick(self) -> None:
        ts = now_ts()

        expired_rouls = await db.fetch_all(
            "SELECT id, ends_at FROM roulettes WHERE status = 'active' AND ends_at IS NOT NULL AND ends_at <= ?",
            (ts,),
        )
        for r in expired_rouls:
            await db.upsert_scheduled_task("end_roulette", int(r["id"]), int(r["ends_at"]))

        expired_comps = await db.fetch_all(
            "SELECT id, ends_at FROM competitions WHERE status = 'active' AND ends_at IS NOT NULL AND ends_at <= ?",
            (ts,),
        )
        for c in expired_comps:
            await db.upsert_scheduled_task("end_competition", int(c["id"]), int(c["ends_at"]))

        due_tasks = await db.fetch_all(
            """
            SELECT * FROM scheduled_tasks
            WHERE status = 'pending' AND run_at <= ?
            ORDER BY run_at ASC
            LIMIT 10
            """,
            (ts,),
        )
        for task in due_tasks:
            tid = int(task["id"])
            ttype = task["task_type"]
            ref_id = int(task["ref_id"])
            attempts = int(task["attempts"]) + 1

            await db.execute_write(
                "UPDATE scheduled_tasks SET status = 'running', attempts = ?, updated_at = ? WHERE id = ?",
                (attempts, ts, tid),
            )
            try:
                if ttype == "end_competition":
                    comp = await db.fetch_one("SELECT status FROM competitions WHERE id = ?", (ref_id,))
                    if comp and comp["status"] == "paused":
                        await db.execute_write(
                            "UPDATE scheduled_tasks SET status = 'pending', run_at = ?, updated_at = ? WHERE id = ?",
                            (ts + 3600, ts, tid),
                        )
                        continue
                    ok, info = await finalize_competition(self.bot, ref_id)
                elif ttype == "end_roulette":
                    roul = await db.fetch_one("SELECT status FROM roulettes WHERE id = ?", (ref_id,))
                    if roul and roul["status"] == "paused":
                        await db.execute_write(
                            "UPDATE scheduled_tasks SET status = 'pending', run_at = ?, updated_at = ? WHERE id = ?",
                            (ts + 3600, ts, tid),
                        )
                        continue
                    ok, info = await run_roulette_draw(self.bot, ref_id)
                else:
                    ok, info = True, "مهمة غير معروفة"

                if ok:
                    await db.execute_write(
                        "UPDATE scheduled_tasks SET status = 'completed', last_error = ?, updated_at = ? WHERE id = ?",
                        (info[:250], now_ts(), tid),
                    )
                else:
                    next_st = "pending" if attempts < 5 else "failed"
                    next_run = now_ts() + 5
                    await db.execute_write(
                        """
                        UPDATE scheduled_tasks
                        SET status = ?, run_at = ?, last_error = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (next_st, next_run, info[:250], now_ts(), tid),
                    )
            except Exception as exc:
                logger.exception("Failed executing scheduled task %s (%s): %s", tid, ttype, exc)
                next_status = "pending" if attempts < 5 else "failed"
                next_run = now_ts() + 5
                await db.execute_write(
                    """
                    UPDATE scheduled_tasks
                    SET status = ?, run_at = ?, last_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (next_status, next_run, str(exc)[:250], now_ts(), tid),
                )


scheduler: Optional[TaskScheduler] = None

# ==============================================================================
# اختبار التحقق البشري ثم الاشتراك الإجباري ثم تنفيذ الانضمام أو التصويت
# ==============================================================================
async def enforce_force_sub_prompt(
    bot: Bot,
    user_id: int,
    chat_id: int,
    purpose: str = "general",
    target_id: Optional[int] = None,
    extra_id: Optional[int] = None,
) -> bool:
    """يعيد True إذا كان المستخدم مشتركاً، أو يرسل رسالة الاشتراك الإجباري ويعيد False."""
    if user_id == OWNER_ID:
        return True
    is_sub, missing = await check_user_subscriptions(bot, user_id)
    if is_sub:
        return True
    check_cb = f"chksub:{purpose}:{target_id or 0}:{extra_id or 0}"
    txt = (
        "📢 <b>الاشتراك الإجباري مطلوب</b>\n\n"
        "لا يمكنك استخدام البوت أو المشاركة قبل الاشتراك في جميع القنوات والمجموعات التالية ثم الضغط على زر التحقق:"
    )
    await bot.send_message(
        chat_id=chat_id,
        text=txt,
        reply_markup=build_subscriptions_keyboard(missing, check_cb),
        parse_mode=ParseMode.HTML,
    )
    return False


async def start_verification_flow(
    bot: Bot,
    user_id: int,
    chat_id: int,
    purpose: str,
    target_id: Optional[int] = None,
    extra_id: Optional[int] = None,
) -> None:
    if not await enforce_force_sub_prompt(bot, user_id, chat_id, purpose, target_id, extra_id):
        return

    cap_enabled = await db.get_setting("global_captcha", "1")
    if cap_enabled != "1":
        user_row = await db.fetch_one("SELECT first_name, last_name, username FROM users WHERE user_id = ?", (user_id,))
        disp = (
            f"{user_row['first_name'] or ''} {user_row['last_name'] or ''}".strip()
            if user_row
            else f"User {user_id}"
        ) or f"User {user_id}"
        uname = user_row["username"] if user_row else None
        await complete_verified_purpose(bot, user_id, chat_id, disp, uname, purpose, target_id, extra_id)
        return

    ts = now_ts()
    await db.execute_write(
        "UPDATE verification_sessions SET status = 'expired' WHERE user_id = ? AND status = 'pending'",
        (user_id,),
    )
    chosen = secrets.choice(FRUIT_POOL)
    correct_code, correct_label = chosen

    others = [item for item in FRUIT_POOL if item[0] != correct_code]
    distractors: list[tuple[str, str]] = []
    pool_copy = list(others)
    while len(distractors) < 3 and pool_copy:
        idx = secrets.randbelow(len(pool_copy))
        distractors.append(pool_copy.pop(idx))

    options = [chosen] + distractors
    shuffled: list[tuple[str, str]] = []
    temp = list(options)
    while temp:
        idx = secrets.randbelow(len(temp))
        shuffled.append(temp.pop(idx))

    session_id = await db.execute_write(
        """
        INSERT INTO verification_sessions (
            user_id, purpose, target_id, extra_id, expected_fruit,
            attempts_used, max_attempts, status, created_at, expires_at
        ) VALUES (?, ?, ?, ?, ?, 0, ?, 'pending', ?, ?)
        """,
        (user_id, purpose, target_id, extra_id, correct_code, MAX_VERIFY_ATTEMPTS, ts, ts + 600),
    )

    text = (
        "🛡️ <b>اختبار التحقق البشري</b>\n\n"
        f"يرجى اختيار العنصر الصحيح التالي: <b>{e(correct_label)}</b>\n"
        f"• المحاولات المتاحة: <b>{MAX_VERIFY_ATTEMPTS}</b>"
    )
    await bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=build_captcha_keyboard(session_id, shuffled),
        parse_mode=ParseMode.HTML,
    )


async def complete_verified_purpose(
    bot: Bot,
    user_id: int,
    chat_id: int,
    display_name: str,
    username: Optional[str],
    purpose: str,
    target_id: Optional[int],
    extra_id: Optional[int],
) -> None:
    if not await enforce_force_sub_prompt(bot, user_id, chat_id, purpose, target_id, extra_id):
        return

    if purpose == "join_comp" and target_id:
        await process_join_competition(bot, user_id, chat_id, display_name, username, target_id)
    elif purpose == "vote_comp" and target_id and extra_id:
        await process_cast_vote(bot, user_id, chat_id, target_id, extra_id)
    elif purpose == "join_roulette" and target_id:
        await process_join_roulette(bot, user_id, chat_id, display_name, username, target_id)
    else:
        await bot.send_message(
            chat_id=chat_id,
            text="🟢 تم التحقق من هويتك واشتراكك بنجاح!",
            parse_mode=ParseMode.HTML,
        )


async def process_join_competition(
    bot: Bot,
    user_id: int,
    chat_id: int,
    display_name: str,
    username: Optional[str],
    competition_id: int,
) -> None:
    comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (competition_id,))
    if not comp or comp["status"] != "active":
        await bot.send_message(chat_id=chat_id, text="⚠️ هذه المسابقة غير نشطة حالياً أو قد انتهت.")
        return

    status, part_row = await db.register_competition_participant(
        competition_id, user_id, display_name, username
    )
    if status == "already_joined" and part_row:
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"ℹ️ أنت مسجل مسبقاً في مسابقة <b>{e(comp['title'])}</b>\n"
                f"🔢 رقم مشاركتك: <code>{format_comp_code(int(part_row['contestant_number']))}</code>"
            ),
            parse_mode=ParseMode.HTML,
        )
        return
    if status == "full":
        await bot.send_message(chat_id=chat_id, text="⚠️ عذراً، اكتمل الحد الأقصى لعدد المشاركين في هذه المسابقة.")
        return
    if status != "joined" or not part_row:
        await bot.send_message(chat_id=chat_id, text="⚠️ تعذر تسجيل مشاركتك حالياً.")
        return

    contestant_num = int(part_row["contestant_number"])
    me = await bot.get_me()
    post_text = format_contestant_post_text(
        comp_title=comp["title"],
        display_name=display_name,
        user_id=user_id,
        username=username,
        contestant_number=contestant_num,
        votes_count=0,
    )
    post_kb = build_contestant_post_keyboard(
        bot_username=me.username or "",
        competition_id=competition_id,
        contestant_number=contestant_num,
        votes_count=0,
    )
    msg_id = await safe_send_channel_text(bot, comp["pub_channel"], post_text, reply_markup=post_kb)
    if msg_id:
        await db.execute_write(
            "UPDATE competition_participants SET post_msg_id = ? WHERE id = ?",
            (msg_id, int(part_row["id"])),
        )

    await bot.send_message(
        chat_id=chat_id,
        text=(
            f"🟢 <b>تم تسجيلك رسمياً في المسابقة!</b>\n\n"
            f"🏆 المسابقة: <b>{e(comp['title'])}</b>\n"
            f"{format_user_identity(user_id, display_name, username)}\n"
            f"🔢 رقم المشارك: <code>{format_comp_code(contestant_num)}</code>\n"
            f"📢 تم نشر بطاقة مشاركتك في قناة المسابقة."
        ),
        parse_mode=ParseMode.HTML,
    )


async def process_cast_vote(
    bot: Bot,
    user_id: int,
    chat_id: int,
    competition_id: int,
    contestant_number: int,
) -> None:
    comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (competition_id,))
    if not comp or comp["status"] != "active":
        await bot.send_message(chat_id=chat_id, text="⚠️ المسابقة غير متاحة للتصويت حالياً.")
        return

    if not await enforce_force_sub_prompt(bot, user_id, chat_id, "vote_comp", competition_id, contestant_number):
        return

    part = await db.fetch_one(
        """
        SELECT * FROM competition_participants
        WHERE competition_id = ? AND contestant_number = ? AND is_disqualified = 0
        """,
        (competition_id, contestant_number),
    )
    if not part:
        await bot.send_message(chat_id=chat_id, text="⚠️ رقم المتسابق غير صحيح أو تم استبعاده.")
        return

    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🟢 تأكيد التصويت الآن", style="success", callback_data=f"vconfirm:{competition_id}:{int(part['id'])}"),
        colored_btn("🔵 إلغاء", style="primary", callback_data="vcancel"),
    )
    await bot.send_message(
        chat_id=chat_id,
        text=(
            f"🗳️ <b>تأكيد التصويت</b>\n\n"
            f"🏆 المسابقة: <b>{e(comp['title'])}</b>\n"
            f"👤 المتسابق: <b>{clickable_user_link(int(part['user_id']), part['display_name'])}</b>\n"
            f"🔢 الرقم: <code>{format_comp_code(int(part['contestant_number']))}</code>\n\n"
            "تنبيه: يُحتسب صوت واحد فقط لكل مستخدم في المسابقة."
        ),
        reply_markup=b.as_markup(),
        parse_mode=ParseMode.HTML,
    )


async def process_join_roulette(
    bot: Bot,
    user_id: int,
    chat_id: int,
    display_name: str,
    username: Optional[str],
    roulette_id: int,
) -> None:
    roul = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (roulette_id,))
    if not roul or roul["status"] != "active":
        await bot.send_message(chat_id=chat_id, text="⚠️ هذا الروليت غير نشط حالياً أو قد انتهى.")
        return

    status, _ = await db.register_roulette_participant(
        roulette_id, user_id, display_name, username
    )
    if status == "already_joined":
        await bot.send_message(
            chat_id=chat_id,
            text=f"ℹ️ أنت مسجل مسبقاً في روليت <b>{e(roul['title'])}</b>.",
            parse_mode=ParseMode.HTML,
        )
    elif status == "excluded":
        await bot.send_message(chat_id=chat_id, text="⚠️ لا يمكنك المشاركة في هذا الروليت حالياً.")
    elif status == "full":
        await bot.send_message(chat_id=chat_id, text="⚠️ اكتمل العدد المسموح به للمشاركين في هذا الروليت.")
    elif status == "joined":
        await refresh_roulette_announcement_post(bot, roulette_id)
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"🟢 <b>تم تسجيل مشاركتك في الروليت بنجاح!</b>\n\n"
                f"🎡 الروليت: <b>{e(roul['title'])}</b>\n"
                f"🎁 الجائزة: <b>{e(roul['prize_text'])}</b>\n"
                f"{format_user_identity(user_id, display_name, username)}\n\n"
                "سيتم إعلان الفائز فور انتهاء الوقت تلقائياً."
            ),
            parse_mode=ParseMode.HTML,
        )
    else:
        await bot.send_message(chat_id=chat_id, text="⚠️ تعذر تسجيل مشاركتك في الروليت.")


# ==============================================================================
# الراوتر الرئيسي: الأوامر، الروابط العميقة، القائمة الرئيسية، والتحقق
# ==============================================================================
router = Router()


async def guard_user(
    event: Message | CallbackQuery,
    bot: Optional[Bot] = None,
    allow_admin_in_maintenance: bool = True,
    require_sub: bool = True,
) -> Optional[sqlite3.Row]:
    user = event.from_user
    if not user:
        return None
    if not check_rate_limit(user.id):
        if isinstance(event, CallbackQuery):
            await event.answer("⏳ يرجى التمهل قليلاً بين الضغطات.", show_alert=False)
        return None

    row = await db.upsert_user(user.id, user.username, user.first_name, user.last_name)

    ban_row = await db.is_banned(user.id)
    if ban_row:
        reason = ban_row["reason"] if isinstance(ban_row, sqlite3.Row) else "مخالفة القوانين"
        txt = f"🚫 <b>تم حظرك من استخدام البوت.</b>\nالسبب: {e(str(reason))}"
        if isinstance(event, Message):
            await event.answer(txt, parse_mode=ParseMode.HTML)
        else:
            await event.answer("أنت محظور من استخدام البوت.", show_alert=True)
        return None

    maint = await db.get_setting("maintenance_mode", "0")
    if maint == "1":
        is_priv = await db.is_bot_owner_or_admin(user.id)
        if not (allow_admin_in_maintenance and is_priv):
            txt = "🔧 <b>البوت قيد الصيانة حالياً</b>\nيرجى المحاولة لاحقاً."
            if isinstance(event, Message):
                await event.answer(txt, parse_mode=ParseMode.HTML)
            else:
                await event.answer("البوت قيد الصيانة حالياً.", show_alert=True)
            return None

    if require_sub and user.id != OWNER_ID:
        active_bot = bot or getattr(event, "bot", None)
        if active_bot:
            is_sub, missing = await check_user_subscriptions(active_bot, user.id)
            if not is_sub:
                check_cb = "chksub:general:0:0"
                txt = (
                    "📢 <b>الاشتراك الإجباري مطلوب</b>\n\n"
                    "يجب الاشتراك في جميع القنوات والمجموعات التالية أولاً حتى يعمل البوت معك:"
                )
                if isinstance(event, Message):
                    await event.answer(
                        txt,
                        reply_markup=build_subscriptions_keyboard(missing, check_cb),
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await event.answer("يجب الاشتراك في القنوات والمجموعات أولاً.", show_alert=True)
                    if event.message:
                        await event.message.answer(
                            txt,
                            reply_markup=build_subscriptions_keyboard(missing, check_cb),
                            parse_mode=ParseMode.HTML,
                        )
                return None

    return row


@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery) -> None:
    await cb.answer()


@router.message(CommandStart())
async def cmd_start(msg: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    user_row = await guard_user(msg, bot=bot, require_sub=False)
    if not user_row or not msg.from_user:
        return

    is_bot_owner = msg.from_user.id == OWNER_ID
    payload = (command.args or "").strip()

    if not is_bot_owner:
        is_sub, missing = await check_user_subscriptions(bot, msg.from_user.id)
        if not is_sub:
            p_purpose = "general"
            p_target = 0
            p_extra = 0
            if payload:
                parts = payload.split("_")
                if len(parts) == 2 and parts[0] == "joincomp" and parts[1].isdigit():
                    p_purpose, p_target = "join_comp", int(parts[1])
                elif len(parts) == 3 and parts[0] == "vote" and parts[1].isdigit() and parts[2].isdigit():
                    p_purpose, p_target, p_extra = "vote_comp", int(parts[1]), int(parts[2])
                elif len(parts) == 2 and parts[0] == "joinroul" and parts[1].isdigit():
                    p_purpose, p_target = "join_roulette", int(parts[1])

            check_cb = f"chksub:{p_purpose}:{p_target}:{p_extra}"
            txt = (
                "📢 <b>الاشتراك الإجباري مطلوب</b>\n\n"
                "للمتابعة واستخدام البوت، يرجى الاشتراك في القنوات والمجموعات التالية ثم الضغط على «تحقق من الاشتراك الآن»:"
            )
            await msg.answer(
                txt,
                reply_markup=build_subscriptions_keyboard(missing, check_cb),
                parse_mode=ParseMode.HTML,
            )
            return

    if payload:
        parts = payload.split("_")
        try:
            if payload == "newroul":
                await state.set_state(CreateRouletteStates.title)
                await msg.answer("🎡 <b>إنشاء روليت جديدة</b>\nأرسل الآن <b>اسم الروليت</b>:", parse_mode=ParseMode.HTML)
                return

            if len(parts) == 2 and parts[0] == "joincomp" and parts[1].isdigit():
                comp_id = int(parts[1])
                comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (comp_id,))
                if not comp or comp["status"] != "active":
                    await msg.answer("⚠️ هذه المسابقة غير نشطة أو انتهت.", reply_markup=main_reply_keyboard(is_bot_owner))
                    return
                await start_verification_flow(bot, msg.from_user.id, msg.chat.id, "join_comp", comp_id, None)
                return

            if len(parts) == 3 and parts[0] == "vote" and parts[1].isdigit() and parts[2].isdigit():
                comp_id = int(parts[1])
                c_num = int(parts[2])
                comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (comp_id,))
                if not comp or comp["status"] != "active":
                    await msg.answer("⚠️ التصويت متوقف حالياً لأن المسابقة غير نشطة.", reply_markup=main_reply_keyboard(is_bot_owner))
                    return
                await start_verification_flow(bot, msg.from_user.id, msg.chat.id, "vote_comp", comp_id, c_num)
                return

            if len(parts) == 3 and parts[0] == "code" and parts[1].isdigit() and parts[2].isdigit():
                comp_id = int(parts[1])
                c_num = int(parts[2])
                part = await db.fetch_one(
                    "SELECT display_name FROM competition_participants WHERE competition_id = ? AND contestant_number = ?",
                    (comp_id, c_num),
                )
                code_str = format_comp_code(c_num)
                p_name = e(part["display_name"]) if part else ""
                await msg.answer(
                    f"📋 <b>كود المتسابق {p_name}:</b>\n<code>{code_str}</code>",
                    reply_markup=main_reply_keyboard(is_bot_owner),
                    parse_mode=ParseMode.HTML,
                )
                return

            if len(parts) == 2 and parts[0] == "joinroul" and parts[1].isdigit():
                roul_id = int(parts[1])
                roul = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (roul_id,))
                if not roul or roul["status"] != "active":
                    await msg.answer("⚠️ هذا الروليت غير نشط حالياً أو قد انتهى.", reply_markup=main_reply_keyboard(is_bot_owner))
                    return
                await start_verification_flow(bot, msg.from_user.id, msg.chat.id, "join_roulette", roul_id, None)
                return
        except Exception as exc:
            logger.warning("Invalid start payload %r: %s", payload, exc)

    welcome_note = await db.get_setting("welcome_note", "")
    text = (
        "🎡 <b>مرحباً بك في NOVA ROULETTE</b>\n\n"
        f"{e(welcome_note)}\n\n"
        "يمكنك إنشاء مسابقة أو روليت لقناتك مباشرة أو الانضمام والمساهمة في المسابقات النشطة:"
    )
    await msg.answer(text, reply_markup=main_reply_keyboard(is_bot_owner), parse_mode=ParseMode.HTML)


@router.callback_query(F.data.startswith("rpub:reroll:"))
async def cb_public_roulette_reroll(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user:
        return
    rid = int((cb.data or "").split(":")[-1])
    r = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    fallback_roul: Optional[dict[str, Any]] = None
    fallback_parts: Optional[list[dict[str, Any]]] = None

    if r:
        if not await db.can_manage_roulette(cb.from_user.id, r):
            await cb.answer("⛔ اختيار فائز آخر مخصص لصاحب الروليت أو إدارة البوت.", show_alert=True)
            return
    else:
        if cb.from_user.id != OWNER_ID and cb.message and cb.message.chat:
            try:
                member = await bot.get_chat_member(cb.message.chat.id, cb.from_user.id)
                if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
                    await cb.answer("⛔ اختيار فائز آخر مخصص لصاحب الروليت أو مشرفي القناة.", show_alert=True)
                    return
            except Exception:
                await cb.answer("⛔ غير مسموح.", show_alert=True)
                return
        if cb.message and cb.message.html_text:
            txt_html = cb.message.html_text
            lines_h = [ln.strip() for ln in txt_html.splitlines() if ln.strip()]
            title_guess = "روليت"
            for ln in reversed(lines_h):
                if "• " in ln and "&gt;" in ln:
                    clean_ln = re.sub(r"<[^>]+>", "", ln).lstrip("• ").strip()
                    title_guess = clean_ln.split(" > ")[0].strip() or title_guess
                    break
            fallback_roul = {
                "id": rid,
                "title": title_guess,
                "pub_channel": str(cb.message.chat.id),
                "winners_count": 1,
                "allow_repeat_winner": 0,
                "created_by": cb.from_user.id,
            }
            parsed_parts: list[dict[str, Any]] = []
            for m in re.finditer(r'href="tg://user\?id=(\d+)"[^>]*>([^<]+)</a>', txt_html):
                uid_m = int(m.group(1))
                name_m = html.unescape(m.group(2))
                parsed_parts.append({"user_id": uid_m, "display_name": name_m, "username": None})
            if len(parsed_parts) > 1:
                fallback_parts = parsed_parts[1:]
            elif len(parsed_parts) == 1:
                fallback_parts = parsed_parts

    ok, info = await run_roulette_draw(
        bot,
        rid,
        cb.from_user.id,
        is_reroll=True,
        reroll_reason="اختيار فائز آخر",
        fallback_roul=fallback_roul,
        fallback_participants=fallback_parts,
    )
    await cb.answer(info if ok else "⚠️ تعذر اختيار فائز آخر.", show_alert=False)


@router.callback_query(F.data.startswith("cap:"))
async def cb_captcha_answer(cb: CallbackQuery, bot: Bot) -> None:
    user_row = await guard_user(cb, bot=bot, require_sub=False)
    if not user_row or not cb.from_user or not cb.message:
        return

    parts = (cb.data or "").split(":")
    if len(parts) != 3 or not parts[1].isdigit():
        await cb.answer("بيانات غير صالحة.", show_alert=True)
        return

    session_id = int(parts[1])
    chosen_code = parts[2]

    sess = await db.fetch_one(
        "SELECT * FROM verification_sessions WHERE id = ? AND user_id = ?",
        (session_id, cb.from_user.id),
    )
    if not sess or sess["status"] != "pending":
        await cb.answer("انتهت صلاحية جلسة التحقق، أعد المحاولة.", show_alert=True)
        return

    if now_ts() > int(sess["expires_at"]):
        await db.execute_write("UPDATE verification_sessions SET status = 'expired' WHERE id = ?", (session_id,))
        await cb.answer("انتهى وقت اختبار التحقق.", show_alert=True)
        return

    if chosen_code == sess["expected_fruit"]:
        ts = now_ts()
        await db.execute_write(
            "UPDATE verification_sessions SET status = 'passed' WHERE id = ?",
            (session_id,),
        )
        await db.execute_write(
            "UPDATE users SET verified_human = 1, last_verified_at = ? WHERE user_id = ?",
            (ts, cb.from_user.id),
        )
        await cb.answer("🟢 تم اجتياز التحقق البشري بنجاح!", show_alert=False)
        try:
            await cb.message.delete()
        except Exception:
            pass

        display_name = cb.from_user.full_name or cb.from_user.first_name or f"User {cb.from_user.id}"
        target_id = int(sess["target_id"]) if sess["target_id"] is not None else None
        extra_id = int(sess["extra_id"]) if sess["extra_id"] is not None else None
        await complete_verified_purpose(
            bot=bot,
            user_id=cb.from_user.id,
            chat_id=cb.message.chat.id,
            display_name=display_name,
            username=cb.from_user.username,
            purpose=sess["purpose"],
            target_id=target_id,
            extra_id=extra_id,
        )
    else:
        attempts_used = int(sess["attempts_used"]) + 1
        max_attempts = int(sess["max_attempts"])
        if attempts_used >= max_attempts:
            await db.execute_write(
                "UPDATE verification_sessions SET attempts_used = ?, status = 'failed' WHERE id = ?",
                (attempts_used, session_id),
            )
            await cb.answer("❌ استنفدت محاولات التحقق المسموحة.", show_alert=True)
            try:
                await cb.message.edit_text(
                    "❌ <b>فشل التحقق البشري</b>\nتم استنفاد المحاولات المسموحة لهذه الجلسة.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        else:
            await db.execute_write(
                "UPDATE verification_sessions SET attempts_used = ? WHERE id = ?",
                (attempts_used, session_id),
            )
            rem = max_attempts - attempts_used
            await cb.answer(f"❌ اختيار خاطئ! المتبقي: {rem} محاولة", show_alert=True)


@router.callback_query(F.data.startswith("chksub:"))
async def cb_check_subscription(cb: CallbackQuery, bot: Bot) -> None:
    user_row = await guard_user(cb, bot=bot, require_sub=False)
    if not user_row or not cb.from_user or not cb.message:
        return

    parts = (cb.data or "").split(":")
    if len(parts) != 4:
        await cb.answer("طلب غير صالح.", show_alert=True)
        return

    purpose = parts[1]
    target_id = int(parts[2]) if parts[2].isdigit() and int(parts[2]) > 0 else None
    extra_id = int(parts[3]) if parts[3].isdigit() and int(parts[3]) > 0 else None

    is_sub, missing = await check_user_subscriptions(bot, cb.from_user.id)
    if not is_sub:
        await cb.answer("❌ لم يتم رصد اشتراكك في جميع الجهات المطلوبة بعد.", show_alert=True)
        try:
            await cb.message.edit_reply_markup(
                reply_markup=build_subscriptions_keyboard(missing, cb.data or "")
            )
        except Exception:
            pass
        return

    await cb.answer("🟢 تم التحقق من الاشتراك بنجاح!", show_alert=False)
    try:
        await cb.message.delete()
    except Exception:
        pass

    if purpose == "general":
        welcome_note = await db.get_setting("welcome_note", "")
        await cb.message.answer(
            f"🟢 <b>تم التحقق من اشتراكك بنجاح!</b>\n\n{e(welcome_note)}",
            reply_markup=main_reply_keyboard(cb.from_user.id == OWNER_ID),
            parse_mode=ParseMode.HTML,
        )
        return

    display_name = cb.from_user.full_name or cb.from_user.first_name or f"User {cb.from_user.id}"
    await complete_verified_purpose(
        bot=bot,
        user_id=cb.from_user.id,
        chat_id=cb.message.chat.id,
        display_name=display_name,
        username=cb.from_user.username,
        purpose=purpose,
        target_id=target_id,
        extra_id=extra_id,
    )


@router.callback_query(F.data.startswith("vconfirm:"))
async def cb_vote_confirm(cb: CallbackQuery, bot: Bot) -> None:
    user_row = await guard_user(cb, bot=bot)
    if not user_row or not cb.from_user or not cb.message:
        return

    parts = (cb.data or "").split(":")
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        await cb.answer("بيانات التصويت غير صالحة.", show_alert=True)
        return

    comp_id = int(parts[1])
    part_id = int(parts[2])

    res = await db.cast_vote_atomic(comp_id, cb.from_user.id, part_id)
    if not res["ok"]:
        await cb.answer(res["msg"], show_alert=True)
        try:
            await cb.message.edit_text(f"⚠️ {e(res['msg'])}", parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return

    for apid in res.get("affected_part_ids", [part_id]):
        if post_batcher:
            post_batcher.schedule_update(comp_id, int(apid))

    await cb.answer("🟢 تم تسجيل صوتك بنجاح!", show_alert=False)
    try:
        await cb.message.edit_text(
            f"🟢 <b>{e(res['msg'])}</b>",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass


@router.callback_query(F.data == "vcancel")
async def cb_vote_cancel(cb: CallbackQuery) -> None:
    if cb.message:
        try:
            await cb.message.edit_text("🔵 تم إلغاء عملية التصويت.", parse_mode=ParseMode.HTML)
        except Exception:
            pass
    await cb.answer("تم الإلغاء")


# ==============================================================================
# أزرار القائمة الرئيسية للمستخدمين (عامة للجميع)
# ==============================================================================
@router.message(F.text == "🏆 المسابقات")
async def menu_competitions(msg: Message, bot: Bot) -> None:
    if not await guard_user(msg, bot=bot) or not msg.from_user:
        return
    comps = await db.fetch_all(
        "SELECT * FROM competitions WHERE status = 'active' ORDER BY id DESC LIMIT 10"
    )
    if not comps:
        await msg.answer("🏆 لا توجد مسابقات نشطة في الوقت الحالي.")
        return

    me = await bot.get_me()
    b = InlineKeyboardBuilder()
    lines = ["🏆 <b>المسابقات النشطة حالياً:</b>\n"]
    ts = now_ts()
    for c in comps:
        rem = max(0, int(c["ends_at"] or ts) - ts)
        lines.append(f"• <b>{e(c['title'])}</b> — المتبقي: <code>{format_duration_ar(rem)}</code>")
        b.row(
            colored_btn(
                f"🟢 انضم إلى: {c['title'][:28]}",
                style="success",
                url=f"https://t.me/{me.username}?start=joincomp_{c['id']}",
            )
        )
    await msg.answer("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)


@router.message(F.text == "🎡 الروليت")
async def menu_roulettes(msg: Message, bot: Bot) -> None:
    if not await guard_user(msg, bot=bot) or not msg.from_user:
        return
    rouls = await db.fetch_all(
        "SELECT * FROM roulettes WHERE status = 'active' ORDER BY id DESC LIMIT 10"
    )
    if not rouls:
        await msg.answer("🎡 لا توجد سحوبات روليت نشطة في الوقت الحالي.")
        return

    me = await bot.get_me()
    b = InlineKeyboardBuilder()
    lines = ["🎡 <b>الروليت النشطة حالياً:</b>\n"]
    ts = now_ts()
    for r in rouls:
        p_cnt = (await db.fetch_one("SELECT COUNT(*) AS cnt FROM roulette_participants WHERE roulette_id = ? AND is_excluded = 0", (int(r["id"]),)))["cnt"]  # type: ignore[index]
        max_txt = str(r["max_participants"]) if r["max_participants"] is not None else "∞"
        rem = max(0, int(r["ends_at"] or ts) - ts)
        lines.append(
            f"• <b>{e(r['title'])}</b> | الجائزة: <b>{e(r['prize_text'])}</b> | المشاركون: <b>{p_cnt}/{max_txt}</b> | المتبقي: <code>{format_duration_ar(rem)}</code>"
        )
        b.row(
            colored_btn(
                f"🟢 شارك في: {r['title'][:28]}",
                style="success",
                url=f"https://t.me/{me.username}?start=joinroul_{r['id']}",
            )
        )
    await msg.answer("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)


@router.message(F.text == "➕ إنشاء مسابقة")
async def menu_create_comp(msg: Message, state: FSMContext, bot: Bot) -> None:
    if not await guard_user(msg, bot=bot) or not msg.from_user:
        return
    await state.clear()
    await state.set_state(CreateCompStates.title)
    await msg.answer(
        "🏆 <b>إنشاء مسابقة جديدة لقناتك (1/9)</b>\n"
        "تأكد أن البوت مشرف في القناة التي ستنشر فيها المسابقة.\n"
        "أرسل الآن <b>اسم المسابقة</b>:",
        parse_mode=ParseMode.HTML,
    )


@router.message(F.text == "➕ إنشاء روليت")
async def menu_create_roul(msg: Message, state: FSMContext, bot: Bot) -> None:
    if not await guard_user(msg, bot=bot) or not msg.from_user:
        return
    await state.clear()
    await state.set_state(CreateRouletteStates.title)
    await msg.answer(
        "🎡 <b>إنشاء روليت جديدة لقناتك</b>\n"
        "تأكد أن البوت مشرف في القناة التي ستنشر فيها الروليت.\n"
        "أرسل الآن <b>اسم الروليت</b>:",
        parse_mode=ParseMode.HTML,
    )


@router.message(F.text == "📂 مسابقاتي وروليتاتي")
async def menu_my_items(msg: Message, bot: Bot) -> None:
    if not await guard_user(msg, bot=bot) or not msg.from_user:
        return
    uid = msg.from_user.id
    comps = await db.fetch_all(
        "SELECT * FROM competitions WHERE created_by = ? AND status != 'draft' ORDER BY id DESC LIMIT 10",
        (uid,),
    )
    rouls = await db.fetch_all(
        "SELECT * FROM roulettes WHERE created_by = ? AND status != 'draft' ORDER BY id DESC LIMIT 10",
        (uid,),
    )
    if not comps and not rouls:
        await msg.answer("📂 لم تقم بإنشاء أي مسابقات أو روليت نشطة بعد.")
        return

    b = InlineKeyboardBuilder()
    for c in comps:
        mode_lbl = "تلقائي" if (c["winner_announce_mode"] or "auto") == "auto" else "يدوي"
        b.row(
            colored_btn(
                f"🏆 [{c['status']}|{mode_lbl}] {c['title'][:24]}",
                style="success" if c["status"] == "active" else "primary",
                callback_data=f"acomp:view:{c['id']}",
            )
        )
    for r in rouls:
        b.row(
            colored_btn(
                f"🎡 [{r['status']}] {r['title'][:26]}",
                style="primary",
                callback_data=f"aroul:view:{r['id']}",
            )
        )
    await msg.answer("📂 <b>مسابقاتك وروليتاتك الحالية (اضغط للإدارة أو إعلان الفائز):</b>", reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)


@router.message(F.text == "👤 حسابي")
async def menu_my_account(msg: Message, bot: Bot) -> None:
    user_row = await guard_user(msg, bot=bot)
    if not user_row or not msg.from_user:
        return

    uid = msg.from_user.id
    comp_joins = await db.fetch_one(
        "SELECT COUNT(*) AS cnt FROM competition_participants WHERE user_id = ? AND is_disqualified = 0",
        (uid,),
    )
    roul_joins = await db.fetch_one(
        "SELECT COUNT(*) AS cnt FROM roulette_participants WHERE user_id = ? AND is_excluded = 0",
        (uid,),
    )
    votes_cast = await db.fetch_one(
        "SELECT COUNT(*) AS cnt FROM votes WHERE voter_user_id = ? AND is_valid = 1",
        (uid,),
    )
    my_comps_cnt = (await db.fetch_one("SELECT COUNT(*) AS cnt FROM competitions WHERE created_by = ? AND status != 'draft'", (uid,)))["cnt"]  # type: ignore[index]
    my_rouls_cnt = (await db.fetch_one("SELECT COUNT(*) AS cnt FROM roulettes WHERE created_by = ? AND status != 'draft'", (uid,)))["cnt"]  # type: ignore[index]
    ver_status = "🟢 موثق" if user_row["verified_human"] else "🔵 غير موثق بعد"

    txt = (
        "👤 <b>ملفي الشخصي</b>\n\n"
        f"{format_user_identity(uid, msg.from_user.full_name, msg.from_user.username)}\n"
        f"• حالة التحقق البشري: {ver_status}\n"
        f"• المسابقات النشطة/المنتهية التي أنشأتها: <b>{my_comps_cnt}</b>\n"
        f"• الروليت النشطة التي أنشأتها: <b>{my_rouls_cnt}</b>\n"
        f"• مشاركات المسابقات: <b>{comp_joins['cnt'] if comp_joins else 0}</b>\n"
        f"• مشاركات الروليت النشطة: <b>{roul_joins['cnt'] if roul_joins else 0}</b>\n"
        f"• الأصوات الممنوحة: <b>{votes_cast['cnt'] if votes_cast else 0}</b>"
    )
    await msg.answer(txt, parse_mode=ParseMode.HTML)


@router.message(F.text == "📊 إحصائيات عامة")
async def menu_public_stats(msg: Message, bot: Bot) -> None:
    if not await guard_user(msg, bot=bot):
        return

    u_cnt = (await db.fetch_one("SELECT COUNT(*) AS c FROM users"))["c"]  # type: ignore[index]
    c_total = (await db.fetch_one("SELECT COUNT(*) AS c FROM competitions WHERE status != 'draft'"))["c"]  # type: ignore[index]
    c_act = (await db.fetch_one("SELECT COUNT(*) AS c FROM competitions WHERE status = 'active'"))["c"]  # type: ignore[index]
    c_end = (await db.fetch_one("SELECT COUNT(*) AS c FROM competitions WHERE status = 'ended'"))["c"]  # type: ignore[index]
    r_act = (await db.fetch_one("SELECT COUNT(*) AS c FROM roulettes WHERE status = 'active'"))["c"]  # type: ignore[index]
    v_cnt = (await db.fetch_one("SELECT COUNT(*) AS c FROM votes WHERE is_valid = 1"))["c"]  # type: ignore[index]
    r_part = (await db.fetch_one("SELECT COUNT(*) AS c FROM roulette_participants WHERE is_excluded = 0"))["c"]  # type: ignore[index]
    ver_ok = (await db.fetch_one("SELECT COUNT(*) AS c FROM verification_sessions WHERE status = 'passed'"))["c"]  # type: ignore[index]
    ban_cnt = (await db.fetch_one("SELECT COUNT(*) AS c FROM banned_users"))["c"]  # type: ignore[index]

    txt = (
        "📊 <b>إحصائيات NOVA ROULETTE العامة</b>\n\n"
        f"• إجمالي المستخدمين: <b>{u_cnt}</b>\n"
        f"• الروليت النشطة حالياً: <b>{r_act}</b>\n"
        f"• إجمالي المسابقات: <b>{c_total}</b>\n"
        f"• المسابقات النشطة: <b>{c_act}</b>\n"
        f"• المسابقات المنتهية: <b>{c_end}</b>\n"
        f"• إجمالي التصويتات الموثقة: <b>{v_cnt}</b>\n"
        f"• المشاركات في الروليت النشطة: <b>{r_part}</b>\n"
        f"• مرات التحقق الناجح: <b>{ver_ok}</b>\n"
        f"• عدد الحسابات المحظورة: <b>{ban_cnt}</b>"
    )
    await msg.answer(txt, parse_mode=ParseMode.HTML)


@router.message(F.text == "ℹ️ المساعدة")
async def menu_help(msg: Message, bot: Bot) -> None:
    if not await guard_user(msg, bot=bot):
        return
    txt = (
        "ℹ️ <b>دليل استخدام NOVA ROULETTE</b>\n\n"
        "1️⃣ <b>إنشاء مسابقة أو روليت:</b> أي مستخدم يمكنه إنشاء مسابقة أو روليت لقناته بعد رفع البوت كمشرف فيها.\n"
        "2️⃣ <b>إعلان الفائز في المسابقة:</b> عند إنشاء المسابقة يمكنك اختيار <b>إعلان تلقائي من البوت</b> أو <b>إعلان يدوي من صاحب المسابقة</b>.\n"
        "3️⃣ <b>المشاركة والتصويت:</b> يتم التحقق البشري والاشتراك الإجباري تلقائياً، ويُحتسب صوت واحد لكل مستخدم.\n"
        "4️⃣ <b>الروليت:</b> يظهر عدد المشاركين مباشرة في المنشور ويتحدث تلقائياً، ويحسم البوت الفائز عشوائياً فور انتهاء الوقت وينشر النتيجة فوراً في القناة ثم يحذف الروليت تلقائياً من البوت."
    )
    await msg.answer(txt, parse_mode=ParseMode.HTML)


# ==============================================================================
# فحص الصلاحيات (صاحب المسابقة/الروليت + مشرفو البوت + مالك البوت)
# ==============================================================================
async def require_bot_admin(event: Message | CallbackQuery, perm_field: Optional[str] = None) -> Optional[sqlite3.Row]:
    if not event.from_user:
        return None
    adm = await db.get_admin_row(event.from_user.id)
    if not adm:
        if isinstance(event, CallbackQuery):
            await event.answer("⛔ هذا القسم مخصص لإدارة البوت فقط.", show_alert=True)
        else:
            await event.answer("⛔ هذا القسم مخصص لإدارة البوت فقط.")
        return None
    if perm_field and adm["role"] != "owner":
        val = adm[perm_field] if isinstance(adm, sqlite3.Row) else adm.get(perm_field, 0)
        if not val:
            if isinstance(event, CallbackQuery):
                await event.answer("⛔ لا تملك صلاحية تنفيذ هذا الإجراء.", show_alert=True)
            else:
                await event.answer("⛔ لا تملك صلاحية تنفيذ هذا الإجراء.")
            return None
    return adm


@router.message(F.text == "🛠️ لوحة التحكم")
async def open_admin_panel_msg(msg: Message, state: FSMContext) -> None:
    await state.clear()
    adm = await require_bot_admin(msg)
    if not adm:
        return
    role_txt = "المالك الأساسي" if adm["role"] == "owner" else "مشرف"
    await msg.answer(
        f"🛠️ <b>لوحة تحكم NOVA ROULETTE</b>\nالرتبة: <b>{role_txt}</b>",
        reply_markup=owner_panel_keyboard(adm["role"]),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data == "adm:home")
async def open_admin_panel_cb(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    adm = await require_bot_admin(cb)
    if not adm or not cb.message:
        return
    role_txt = "المالك الأساسي" if adm["role"] == "owner" else "مشرف"
    try:
        await cb.message.edit_text(
            f"🛠️ <b>لوحة تحكم NOVA ROULETTE</b>\nالرتبة: <b>{role_txt}</b>",
            reply_markup=owner_panel_keyboard(adm["role"]),
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        await cb.message.answer(
            f"🛠️ <b>لوحة تحكم NOVA ROULETTE</b>\nالرتبة: <b>{role_txt}</b>",
            reply_markup=owner_panel_keyboard(adm["role"]),
            parse_mode=ParseMode.HTML,
        )
    await cb.answer()


@router.callback_query(F.data == "adm:cancel_wizard")
async def cb_cancel_wizard(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if cb.message:
        try:
            await cb.message.edit_text("🔵 تم إلغاء العملية الحالية.", parse_mode=ParseMode.HTML)
        except Exception:
            pass
    await cb.answer("تم الإلغاء")


# ------------------------------------------------------------------------------
# معالج إنشاء مسابقة جديدة (عام لأي مستخدم + اختيار إعلان الفائز تلقائي/يدوي)
# ------------------------------------------------------------------------------
@router.callback_query(F.data == "adm:new_comp")
async def start_new_competition_cb(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.message:
        return
    await state.clear()
    await state.set_state(CreateCompStates.title)
    await cb.message.answer(
        "🏆 <b>إنشاء مسابقة جديدة (1/9)</b>\nأرسل الآن <b>اسم المسابقة</b>:",
        parse_mode=ParseMode.HTML,
    )
    await cb.answer()


@router.message(CreateCompStates.title)
async def comp_step_title(msg: Message, state: FSMContext) -> None:
    title = (msg.text or "").strip()
    if len(title) < 2:
        await msg.answer("⚠️ يرجى إدخال اسم واضح للمسابقة.")
        return
    await state.update_data(title=title)
    await state.set_state(CreateCompStates.description)
    await msg.answer("📝 <b>(2/9)</b> أرسل الآن <b>نص ووصف المسابقة</b>:", parse_mode=ParseMode.HTML)


@router.message(CreateCompStates.description)
async def comp_step_desc(msg: Message, state: FSMContext) -> None:
    desc = (msg.text or "").strip()
    if len(desc) < 3:
        await msg.answer("⚠️ يرجى إدخال نص مناسب للمسابقة.")
        return
    await state.update_data(description=desc)
    await state.set_state(CreateCompStates.media)
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🔵 تخطي (بدون صورة أو فيديو)", style="primary", callback_data="cwiz:skip_media"))
    await msg.answer(
        "🖼️ <b>(3/9)</b> أرسل <b>صورة أو فيديو</b> للمسابقة، أو اضغط تخطي:",
        reply_markup=b.as_markup(),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(CreateCompStates.media, F.data == "cwiz:skip_media")
async def comp_step_media_skip(cb: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(media_type=None, media_file_id=None)
    await state.set_state(CreateCompStates.pub_channel)
    await cb.message.answer(  # type: ignore[union-attr]
        "📢 <b>(4/9)</b> أرسل <b>معرف قناة النشر</b> (مثال: <code>@my_channel</code> أو <code>-1001234567890</code>).\nتأكد من أن البوت مشرف فيها.",
        parse_mode=ParseMode.HTML,
    )
    await cb.answer()


@router.message(CreateCompStates.media)
async def comp_step_media_recv(msg: Message, state: FSMContext) -> None:
    if msg.photo:
        await state.update_data(media_type="photo", media_file_id=msg.photo[-1].file_id)
    elif msg.video:
        await state.update_data(media_type="video", media_file_id=msg.video.file_id)
    else:
        await msg.answer("⚠️ أرسل صورة أو فيديو فقط، أو اضغط على زر التخطي.")
        return
    await state.set_state(CreateCompStates.pub_channel)
    await msg.answer(
        "📢 <b>(4/9)</b> أرسل <b>معرف قناة النشر</b> (مثال: <code>@my_channel</code> أو <code>-1001234567890</code>).",
        parse_mode=ParseMode.HTML,
    )


@router.message(CreateCompStates.pub_channel)
async def comp_step_channel(msg: Message, state: FSMContext, bot: Bot) -> None:
    raw = (msg.text or "").strip()
    chat_ref, _, _ = normalize_channel_input(raw)
    ok, reason, _, _ = await verify_bot_is_admin_in_channel(bot, chat_ref)
    if not ok:
        await msg.answer(f"❌ <b>تعذر اعتماد القناة:</b>\n{e(reason)}\nأرسل قناة أخرى أو صحح صلاحيات البوت ثم أعد الإرسال:", parse_mode=ParseMode.HTML)
        return
    await state.update_data(pub_channel=chat_ref)
    await state.set_state(CreateCompStates.duration)
    await msg.answer(
        "⏱️ <b>(5/9)</b> اختر <b>مدة المسابقة</b>:",
        reply_markup=duration_picker_keyboard("cwiz"),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(CreateCompStates.duration, F.data.startswith("cwiz:dur:"))
async def comp_step_duration_cb(cb: CallbackQuery, state: FSMContext) -> None:
    val = (cb.data or "").split(":")[-1]
    if val == "custom":
        await state.set_state(CreateCompStates.custom_duration)
        await cb.message.answer("⏳ أرسل المدة المخصصة <b>بالدقائق</b> (رقم صحيح أكبر من 0):", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
        await cb.answer()
        return
    await state.update_data(duration_seconds=int(val))
    await state.set_state(CreateCompStates.winners_count)
    await cb.message.answer("🏅 <b>(6/9)</b> أرسل <b>عدد الفائزين</b> (رقم صحيح من 1 فأكثر):", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
    await cb.answer()


@router.message(CreateCompStates.custom_duration)
async def comp_step_custom_dur(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit() or int(txt) <= 0:
        await msg.answer("⚠️ يرجى إدخال رقم صحيح موجب للدقائق.")
        return
    await state.update_data(duration_seconds=int(txt) * 60)
    await state.set_state(CreateCompStates.winners_count)
    await msg.answer("🏅 <b>(6/9)</b> أرسل <b>عدد الفائزين</b> (رقم صحيح من 1 فأكثر):", parse_mode=ParseMode.HTML)


@router.message(CreateCompStates.winners_count)
async def comp_step_winners(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit() or int(txt) < 1:
        await msg.answer("⚠️ أدخل رقماً صحيحاً يبدأ من 1.")
        return
    await state.update_data(winners_count=int(txt))
    await state.set_state(CreateCompStates.winner_announce_mode)
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🟢 إعلان تلقائي من البوت", style="success", callback_data="cwiz:wmode:auto"))
    b.row(colored_btn("🔵 يدوي (أنا صاحب المسابقة أعلن الفائز)", style="primary", callback_data="cwiz:wmode:manual"))
    await msg.answer(
        "📣 <b>(7/9)</b> كيف تريد <b>إعلان الفائز</b> عند انتهاء المسابقة؟\n"
        "• <b>تلقائي:</b> يعلن البوت الفائز في القناة فور انتهاء الوقت.\n"
        "• <b>يدوي:</b> يرسل البوت لك التقرير وأنت تختار وتعلن الفائز بنفسك.",
        reply_markup=b.as_markup(),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(CreateCompStates.winner_announce_mode, F.data.startswith("cwiz:wmode:"))
async def comp_step_announce_mode(cb: CallbackQuery, state: FSMContext) -> None:
    mode = (cb.data or "").split(":")[-1]
    await state.update_data(winner_announce_mode="manual" if mode == "manual" else "auto")
    await state.set_state(CreateCompStates.vote_mode)
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🔵 صوت ثابت (بدون تغيير)", style="primary", callback_data="cwiz:vote:fixed"))
    b.row(colored_btn("🟢 السماح بتغيير الصوت", style="success", callback_data="cwiz:vote:changeable"))
    await cb.message.answer(  # type: ignore[union-attr]
        "🗳️ <b>(8/9)</b> اختر <b>إعداد التصويت</b> في المسابقة:",
        reply_markup=b.as_markup(),
        parse_mode=ParseMode.HTML,
    )
    await cb.answer()


@router.callback_query(CreateCompStates.vote_mode, F.data.startswith("cwiz:vote:"))
async def comp_step_vote(cb: CallbackQuery, state: FSMContext) -> None:
    mode = (cb.data or "").split(":")[-1]
    await state.update_data(allow_vote_change=1 if mode == "changeable" else 0)
    await state.set_state(CreateCompStates.max_participants)
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🟢 غير محدود", style="success", callback_data="cwiz:maxp:0"))
    await cb.message.answer(  # type: ignore[union-attr]
        "👥 <b>(9/9)</b> أرسل <b>الحد الأقصى للمشاركين</b> (رقم صحيح)، أو اضغط «غير محدود»:",
        reply_markup=b.as_markup(),
        parse_mode=ParseMode.HTML,
    )
    await cb.answer()


@router.callback_query(CreateCompStates.max_participants, F.data == "cwiz:maxp:0")
async def comp_step_maxp_unlim(cb: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(max_participants=None)
    await show_competition_preview(cb.message, state, cb.from_user.id)  # type: ignore[arg-type]
    await cb.answer()


@router.message(CreateCompStates.max_participants)
async def comp_step_maxp_num(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit() or int(txt) < 1:
        await msg.answer("⚠️ أدخل رقماً صحيحاً أكبر من 0 أو اضغط «غير محدود».")
        return
    await state.update_data(max_participants=int(txt))
    await show_competition_preview(msg, state, msg.from_user.id)  # type: ignore[arg-type]


async def show_competition_preview(msg: Message, state: FSMContext, user_id: int) -> None:
    data = await state.get_data()
    ts = now_ts()
    dur = int(data["duration_seconds"])
    wmode = data.get("winner_announce_mode", "auto")
    comp_id = await db.execute_write(
        """
        INSERT INTO competitions (
            title, description, media_type, media_file_id, pub_channel,
            duration_seconds, started_at, ends_at, winners_count, winner_announce_mode,
            max_participants, require_force_sub, require_captcha, allow_vote_change,
            recheck_sub_on_vote, status, created_by, created_at, updated_at, results_announced
        ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, 1, 1, ?, 1, 'draft', ?, ?, ?, 0)
        """,
        (
            data["title"],
            data["description"],
            data.get("media_type"),
            data.get("media_file_id"),
            data["pub_channel"],
            dur,
            int(data["winners_count"]),
            wmode,
            data.get("max_participants"),
            int(data.get("allow_vote_change", 0)),
            user_id,
            ts,
            ts,
        ),
    )
    await state.update_data(draft_comp_id=comp_id)
    await state.set_state(CreateCompStates.preview)

    max_p_txt = str(data["max_participants"]) if data.get("max_participants") else "غير محدود"
    wmode_txt = "تلقائي من البوت" if wmode == "auto" else "يدوي (صاحب المسابقة يعلن الفائز)"
    preview_txt = (
        "🔎 <b>معاينة المسابقة قبل النشر</b>\n\n"
        f"• الاسم: <b>{e(data['title'])}</b>\n"
        f"• الوصف: {e(data['description'])}\n"
        f"• الوسائط: <code>{data.get('media_type') or 'بدون'}</code>\n"
        f"• قناة النشر: <code>{e(data['pub_channel'])}</code>\n"
        f"• المدة: <b>{format_duration_ar(dur)}</b>\n"
        f"• عدد الفائزين: <b>{data['winners_count']}</b>\n"
        f"• إعلان الفائز: <b>{wmode_txt}</b>\n"
        f"• تغيير الصوت: <b>{'مسموح' if data.get('allow_vote_change') else 'غير مسموح'}</b>\n"
        f"• الحد الأقصى للمشاركين: <b>{max_p_txt}</b>\n"
        "• التحقق البشري والاشتراك الإجباري: <b>تلقائي عند الدخول</b>"
    )
    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🟢 تأكيد ونشر المسابقة", style="success", callback_data=f"cwiz:publish:{comp_id}"),
        colored_btn("🔵 تعديل البيانات", style="primary", callback_data=f"cwiz:reedit:{comp_id}"),
    )
    b.row(colored_btn("🔵 إلغاء المسودة", style="primary", callback_data=f"cwiz:discard:{comp_id}"))
    await msg.answer(preview_txt, reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)


@router.callback_query(CreateCompStates.preview, F.data.startswith("cwiz:reedit:"))
async def comp_preview_reedit(cb: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    draft_id = data.get("draft_comp_id")
    if draft_id:
        await db.execute_write("DELETE FROM competitions WHERE id = ? AND status = 'draft'", (int(draft_id),))
    await state.set_state(CreateCompStates.title)
    await cb.message.answer("✏️ أعد إرسال <b>اسم المسابقة</b> الجديد:", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
    await cb.answer()


@router.callback_query(CreateCompStates.preview, F.data.startswith("cwiz:discard:"))
async def comp_preview_discard(cb: CallbackQuery, state: FSMContext) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) == 3 and parts[2].isdigit():
        await db.execute_write("DELETE FROM competitions WHERE id = ? AND status = 'draft'", (int(parts[2]),))
    await state.clear()
    await cb.message.edit_text("🔵 تم إلغاء وحذف مسودة المسابقة.", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
    await cb.answer()


@router.callback_query(CreateCompStates.preview, F.data.startswith("cwiz:publish:"))
async def comp_preview_publish(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await cb.answer("معرف المسابقة غير صالح.", show_alert=True)
        return
    comp_id = int(parts[2])
    comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (comp_id,))
    if not comp:
        await cb.answer("المسابقة غير موجودة.", show_alert=True)
        return

    ok, reason, _, _ = await verify_bot_is_admin_in_channel(bot, comp["pub_channel"])
    if not ok:
        await cb.answer("البوت ليس مشرفاً في القناة!", show_alert=True)
        await cb.message.answer(f"❌ تعذر النشر: {e(reason)}", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
        return

    ts = now_ts()
    ends_at = ts + int(comp["duration_seconds"])
    await db.execute_write(
        """
        UPDATE competitions
        SET status = 'active', started_at = ?, ends_at = ?, updated_at = ?
        WHERE id = ?
        """,
        (ts, ends_at, ts, comp_id),
    )
    await db.upsert_scheduled_task("end_competition", comp_id, ends_at)

    me = await bot.get_me()
    join_url = f"https://t.me/{me.username}?start=joincomp_{comp_id}"
    kb = InlineKeyboardBuilder()
    kb.row(colored_btn("🟢 انضم إلى المسابقة", style="success", url=join_url))

    wmode_label = "تلقائي من البوت" if (comp["winner_announce_mode"] or "auto") == "auto" else "يدوي من صاحب المسابقة"
    post_caption = (
        f"🏆 <b>{e(comp['title'])}</b>\n\n"
        f"{e(comp['description'])}\n\n"
        f"🏅 عدد الفائزين: <b>{comp['winners_count']}</b>\n"
        f"📣 إعلان الفائز: <b>{wmode_label}</b>\n"
        f"⏳ المدة: <b>{format_duration_ar(int(comp['duration_seconds']))}</b>"
    )
    target_chat: int | str = (
        int(comp["pub_channel"]) if str(comp["pub_channel"]).lstrip("-").isdigit() else str(comp["pub_channel"])
    )
    msg_id: Optional[int] = None
    try:
        if comp["media_type"] == "photo" and comp["media_file_id"]:
            sent = await bot.send_photo(
                chat_id=target_chat,
                photo=comp["media_file_id"],
                caption=post_caption,
                reply_markup=kb.as_markup(),
                parse_mode=ParseMode.HTML,
            )
            msg_id = sent.message_id
        elif comp["media_type"] == "video" and comp["media_file_id"]:
            sent = await bot.send_video(
                chat_id=target_chat,
                video=comp["media_file_id"],
                caption=post_caption,
                reply_markup=kb.as_markup(),
                parse_mode=ParseMode.HTML,
            )
            msg_id = sent.message_id
        else:
            sent = await bot.send_message(
                chat_id=target_chat,
                text=post_caption,
                reply_markup=kb.as_markup(),
                parse_mode=ParseMode.HTML,
            )
            msg_id = sent.message_id
    except Exception as exc:
        logger.exception("Failed publishing competition %s: %s", comp_id, exc)
        await cb.message.answer(f"❌ حدث خطأ أثناء نشر المسابقة في القناة: {e(str(exc))}", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
        return

    if msg_id:
        await db.execute_write("UPDATE competitions SET announcement_msg_id = ? WHERE id = ?", (msg_id, comp_id))

    await db.log_admin(cb.from_user.id, "create_competition", "competition", str(comp_id), f"نشر مسابقة: {comp['title']}")  # type: ignore[arg-type]
    await state.clear()
    await cb.message.edit_text(  # type: ignore[union-attr]
        f"🟢 <b>تم نشر المسابقة بنجاح وجدولة إنهائها تلقائياً!</b>\nرقم المسابقة: <code>{comp_id}</code>",
        parse_mode=ParseMode.HTML,
    )
    await cb.answer("تم النشر!")


# ------------------------------------------------------------------------------
# معالج إنشاء روليت جديدة (بدون خطوة اختيار طريقة السحب + عرض عدد المشاركين)
# ------------------------------------------------------------------------------
@router.callback_query(F.data == "adm:new_roul")
async def start_new_roulette_cb(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.message:
        return
    await state.clear()
    await state.set_state(CreateRouletteStates.title)
    await cb.message.answer("🎡 <b>إنشاء روليت جديدة</b>\nأرسل الآن <b>اسم الروليت</b>:", parse_mode=ParseMode.HTML)
    await cb.answer()


@router.message(CreateRouletteStates.title)
async def roul_title(msg: Message, state: FSMContext) -> None:
    t = (msg.text or "").strip()
    if len(t) < 2:
        await msg.answer("⚠️ أدخل اسماً واضحاً للروليت.")
        return
    await state.update_data(title=t)
    await state.set_state(CreateRouletteStates.description)
    await msg.answer("📝 أرسل <b>وصف الروليت</b>:", parse_mode=ParseMode.HTML)


@router.message(CreateRouletteStates.description)
async def roul_desc(msg: Message, state: FSMContext) -> None:
    d = (msg.text or "").strip()
    if len(d) < 2:
        await msg.answer("⚠️ أدخل وصفاً للروليت.")
        return
    await state.update_data(description=d)
    await state.set_state(CreateRouletteStates.media)
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🔵 تخطي (بدون صورة/فيديو)", style="primary", callback_data="rwiz:skip_media"))
    await msg.answer("🖼️ أرسل <b>صورة أو فيديو</b> للروليت أو اضغط تخطي:", reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)


@router.callback_query(CreateRouletteStates.media, F.data == "rwiz:skip_media")
async def roul_media_skip(cb: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(media_type=None, media_file_id=None)
    await state.set_state(CreateRouletteStates.prize)
    await cb.message.answer("🎁 أرسل <b>الجائزة أو وصف السحب</b>:", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
    await cb.answer()


@router.message(CreateRouletteStates.media)
async def roul_media_recv(msg: Message, state: FSMContext) -> None:
    if msg.photo:
        await state.update_data(media_type="photo", media_file_id=msg.photo[-1].file_id)
    elif msg.video:
        await state.update_data(media_type="video", media_file_id=msg.video.file_id)
    else:
        await msg.answer("⚠️ أرسل صورة أو فيديو أو اضغط تخطي.")
        return
    await state.set_state(CreateRouletteStates.prize)
    await msg.answer("🎁 أرسل <b>الجائزة أو وصف السحب</b>:", parse_mode=ParseMode.HTML)


@router.message(CreateRouletteStates.prize)
async def roul_prize(msg: Message, state: FSMContext) -> None:
    p = (msg.text or "").strip()
    if not p:
        await msg.answer("⚠️ أدخل وصف الجائزة.")
        return
    await state.update_data(prize_text=p)
    await state.set_state(CreateRouletteStates.pub_channel)
    await msg.answer("📢 أرسل <b>معرف قناة النشر</b> (تأكد من أن البوت مشرف فيها):", parse_mode=ParseMode.HTML)


@router.message(CreateRouletteStates.pub_channel)
async def roul_channel(msg: Message, state: FSMContext, bot: Bot) -> None:
    chat_ref, _, _ = normalize_channel_input((msg.text or "").strip())
    ok, reason, _, _ = await verify_bot_is_admin_in_channel(bot, chat_ref)
    if not ok:
        await msg.answer(f"❌ تعذر اعتماد القناة: {e(reason)}\nأعد إرسال قناة صالحة:", parse_mode=ParseMode.HTML)
        return
    await state.update_data(pub_channel=chat_ref)
    await state.set_state(CreateRouletteStates.duration)
    await msg.answer("⏱️ اختر <b>مدة المشاركة في الروليت</b>:", reply_markup=duration_picker_keyboard("rwiz"), parse_mode=ParseMode.HTML)


@router.callback_query(CreateRouletteStates.duration, F.data.startswith("rwiz:dur:"))
async def roul_dur_cb(cb: CallbackQuery, state: FSMContext) -> None:
    val = (cb.data or "").split(":")[-1]
    if val == "custom":
        await state.set_state(CreateRouletteStates.custom_duration)
        await cb.message.answer("⏳ أرسل المدة المخصصة <b>بالدقائق</b>:", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
        await cb.answer()
        return
    await state.update_data(duration_seconds=int(val))
    await state.set_state(CreateRouletteStates.winners_count)
    await cb.message.answer("🏅 أرسل <b>عدد الفائزين</b> (رقم صحيح من 1 فأكثر):", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
    await cb.answer()


@router.message(CreateRouletteStates.custom_duration)
async def roul_custom_dur(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit() or int(txt) <= 0:
        await msg.answer("⚠️ أدخل رقماً صحيحاً موجباً للدقائق.")
        return
    await state.update_data(duration_seconds=int(txt) * 60)
    await state.set_state(CreateRouletteStates.winners_count)
    await msg.answer("🏅 أرسل <b>عدد الفائزين</b>:", parse_mode=ParseMode.HTML)


@router.message(CreateRouletteStates.winners_count)
async def roul_winners(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit() or int(txt) < 1:
        await msg.answer("⚠️ أدخل رقماً صحيحاً يبدأ من 1.")
        return
    await state.update_data(winners_count=int(txt), draw_method="auto")
    await state.set_state(CreateRouletteStates.allow_repeat_winner)
    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🟢 منع التكرار (افتراضي)", style="success", callback_data="rwiz:rep:0"),
        colored_btn("🔵 السماح بالتكرار", style="primary", callback_data="rwiz:rep:1"),
    )
    await msg.answer(
        "🔁 هل تسمح بتكرار فوز الشخص نفسه إذا كان عدد الفائزين أكبر من 1؟",
        reply_markup=b.as_markup(),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(CreateRouletteStates.allow_repeat_winner, F.data.startswith("rwiz:rep:"))
async def roul_repeat(cb: CallbackQuery, state: FSMContext) -> None:
    v = int((cb.data or "").split(":")[-1])
    await state.update_data(allow_repeat_winner=v, draw_method="auto")
    await state.set_state(CreateRouletteStates.max_participants)
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🟢 غير محدود", style="success", callback_data="rwiz:maxp:0"))
    await cb.message.answer(  # type: ignore[union-attr]
        "👥 أرسل <b>الحد الأقصى للمشاركين</b> أو اضغط «غير محدود»:",
        reply_markup=b.as_markup(),
        parse_mode=ParseMode.HTML,
    )
    await cb.answer()


@router.callback_query(CreateRouletteStates.max_participants, F.data == "rwiz:maxp:0")
async def roul_maxp_unlim(cb: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(max_participants=None)
    await show_roulette_preview(cb.message, state, cb.from_user.id)  # type: ignore[arg-type]
    await cb.answer()


@router.message(CreateRouletteStates.max_participants)
async def roul_maxp_num(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit() or int(txt) < 1:
        await msg.answer("⚠️ أدخل رقماً صحيحاً أكبر من 0 أو اضغط «غير محدود».")
        return
    await state.update_data(max_participants=int(txt))
    await show_roulette_preview(msg, state, msg.from_user.id)  # type: ignore[arg-type]


async def show_roulette_preview(msg: Message, state: FSMContext, user_id: int) -> None:
    data = await state.get_data()
    ts = now_ts()
    dur = int(data["duration_seconds"])
    rid = await db.execute_write(
        """
        INSERT INTO roulettes (
            title, description, prize_text, media_type, media_file_id, pub_channel,
            duration_seconds, started_at, ends_at, winners_count, max_participants,
            draw_method, allow_repeat_winner, require_force_sub, require_captcha,
            status, created_by, created_at, updated_at, results_announced
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, 'auto', ?, 1, 1, 'draft', ?, ?, ?, 0)
        """,
        (
            data["title"],
            data["description"],
            data["prize_text"],
            data.get("media_type"),
            data.get("media_file_id"),
            data["pub_channel"],
            dur,
            int(data["winners_count"]),
            data.get("max_participants"),
            int(data.get("allow_repeat_winner", 0)),
            user_id,
            ts,
            ts,
        ),
    )
    await state.set_state(CreateRouletteStates.preview)
    max_p_txt = str(data["max_participants"]) if data.get("max_participants") else "∞"
    txt = (
        "🔎 <b>معاينة الروليت قبل النشر</b>\n\n"
        f"• الاسم: <b>{e(data['title'])}</b>\n"
        f"• الوصف: {e(data['description'])}\n"
        f"• الجائزة: <b>{e(data['prize_text'])}</b>\n"
        f"• القناة: <code>{e(data['pub_channel'])}</code>\n"
        f"• المدة: <b>{format_duration_ar(dur)}</b>\n"
        f"• الفائزون: <b>{data['winners_count']}</b>\n"
        f"• المشاركون: <b>0/{max_p_txt}</b>"
    )
    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🟢 تأكيد ونشر الروليت", style="success", callback_data=f"rwiz:publish:{rid}"),
        colored_btn("🔵 إلغاء", style="primary", callback_data=f"rwiz:discard:{rid}"),
    )
    await msg.answer(txt, reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)


@router.callback_query(CreateRouletteStates.preview, F.data.startswith("rwiz:discard:"))
async def roul_discard(cb: CallbackQuery, state: FSMContext) -> None:
    rid = int((cb.data or "").split(":")[-1])
    await db.execute_write("DELETE FROM roulettes WHERE id = ? AND status = 'draft'", (rid,))
    await state.clear()
    await cb.message.edit_text("🔵 تم إلغاء الروليت.")  # type: ignore[union-attr]
    await cb.answer()


@router.callback_query(CreateRouletteStates.preview, F.data.startswith("rwiz:publish:"))
async def roul_publish(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    rid = int((cb.data or "").split(":")[-1])
    roul = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    if not roul:
        await cb.answer("الروليت غير موجودة.", show_alert=True)
        return

    ok, reason, _, _ = await verify_bot_is_admin_in_channel(bot, roul["pub_channel"])
    if not ok:
        await cb.answer("البوت ليس مشرفاً في القناة!", show_alert=True)
        await cb.message.answer(f"❌ تعذر النشر: {e(reason)}", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
        return

    ts = now_ts()
    ends_at = ts + int(roul["duration_seconds"])
    await db.execute_write(
        "UPDATE roulettes SET status = 'active', started_at = ?, ends_at = ?, updated_at = ? WHERE id = ?",
        (ts, ends_at, ts, rid),
    )
    roul = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,)) or roul
    await db.upsert_scheduled_task("end_roulette", rid, ends_at)

    me = await bot.get_me()
    kb = build_roulette_join_keyboard(me.username or "", rid)
    cap = build_roulette_channel_post_text(roul, 0)

    target_chat: int | str = (
        int(roul["pub_channel"]) if str(roul["pub_channel"]).lstrip("-").isdigit() else str(roul["pub_channel"])
    )
    msg_id: Optional[int] = None
    try:
        if roul["media_type"] == "photo" and roul["media_file_id"]:
            sent = await bot.send_photo(chat_id=target_chat, photo=roul["media_file_id"], caption=cap, reply_markup=kb, parse_mode=ParseMode.HTML)
            msg_id = sent.message_id
        elif roul["media_type"] == "video" and roul["media_file_id"]:
            sent = await bot.send_video(chat_id=target_chat, video=roul["media_file_id"], caption=cap, reply_markup=kb, parse_mode=ParseMode.HTML)
            msg_id = sent.message_id
        else:
            sent = await bot.send_message(chat_id=target_chat, text=cap, reply_markup=kb, parse_mode=ParseMode.HTML)
            msg_id = sent.message_id
    except Exception as exc:
        await cb.message.answer(f"❌ فشل النشر في القناة: {e(str(exc))}", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
        return

    if msg_id:
        await db.execute_write("UPDATE roulettes SET announcement_msg_id = ? WHERE id = ?", (msg_id, rid))

    await db.log_admin(cb.from_user.id, "create_roulette", "roulette", str(rid), f"نشر روليت: {roul['title']}")  # type: ignore[arg-type]
    await state.clear()
    await cb.message.edit_text("🟢 <b>تم نشر الروليت بنجاح وجدولة السحب تلقائياً!</b>", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
    await cb.answer("تم النشر!")


# ------------------------------------------------------------------------------
# إدارة المسابقات النشطة والمنتهية
# ------------------------------------------------------------------------------
@router.callback_query(F.data == "adm:list_comps")
async def adm_list_comps(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_competitions") or not cb.message:
        return
    comps = await db.fetch_all("SELECT * FROM competitions WHERE status != 'draft' ORDER BY id DESC LIMIT 12")
    b = InlineKeyboardBuilder()
    for c in comps:
        style = "success" if c["status"] == "active" else "primary"
        b.row(
            colored_btn(
                f"🔵 [{c['status']}] {c['title'][:26]}",
                style=style,
                callback_data=f"acomp:view:{c['id']}",
            )
        )
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("📋 <b>إدارة جميع المسابقات:</b>", reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("acomp:view:"))
async def acomp_view(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c:
        await cb.answer("المسابقة غير موجودة.", show_alert=True)
        return
    if not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ هذه المسابقة ليست لك.", show_alert=True)
        return

    p_cnt = (await db.fetch_one("SELECT COUNT(*) AS cnt FROM competition_participants WHERE competition_id = ? AND is_disqualified = 0", (cid,)))["cnt"]  # type: ignore[index]
    v_cnt = (await db.fetch_one("SELECT COUNT(*) AS cnt FROM votes WHERE competition_id = ? AND is_valid = 1", (cid,)))["cnt"]  # type: ignore[index]
    ts = now_ts()
    rem = max(0, int(c["ends_at"] or ts) - ts)
    can_ann = await db.can_announce_comp_winner(cb.from_user.id, c)
    wmode_txt = "تلقائي من البوت" if (c["winner_announce_mode"] or "auto") == "auto" else "يدوي (صاحب المسابقة)"

    txt = (
        f"🏆 <b>تفاصيل المسابقة #{cid}</b>\n\n"
        f"• العنوان: <b>{e(c['title'])}</b>\n"
        f"• صاحب المسابقة: {clickable_user_link(int(c['created_by']), str(c['created_by']))}\n"
        f"• الحالة: <code>{c['status']}</code>\n"
        f"• القناة: <code>{e(c['pub_channel'])}</code>\n"
        f"• إعلان الفائز: <b>{wmode_txt}</b>\n"
        f"• الوقت المتبقي: <b>{format_duration_ar(rem)}</b>\n"
        f"• المشاركون: <b>{p_cnt}</b> | الأصوات: <b>{v_cnt}</b>\n"
        f"• الفائز/النتائج: <b>{e(c['winners_summary'] or 'لم تُعلن بعد')}</b>"
    )
    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🟢 تمديد الوقت", style="success", callback_data=f"acomp:ext:{cid}"),
        colored_btn("🔵 تقصير الوقت", style="primary", callback_data=f"acomp:shrt:{cid}"),
    )
    if c["status"] == "active":
        b.row(colored_btn("🔵 إيقاف مؤقت", style="primary", callback_data=f"acomp:pause:{cid}"))
    elif c["status"] == "paused":
        b.row(colored_btn("🟢 استئناف المسابقة", style="success", callback_data=f"acomp:resume:{cid}"))

    if can_ann:
        b.row(
            colored_btn("🟢 إنهاء المسابقة", style="success", callback_data=f"acomp:end:{cid}"),
            colored_btn("🔵 اختيار وإعلان فائز", style="primary", callback_data=f"acomp:pickwin:{cid}"),
        )
        b.row(colored_btn("🔁 تبديل نمط إعلان الفائز (تلقائي/يدوي)", style="primary", callback_data=f"acomp:togglemode:{cid}"))
    else:
        b.row(colored_btn("🟢 إنهاء المسابقة", style="success", callback_data=f"acomp:end:{cid}"))

    b.row(
        colored_btn("🔵 إعادة نشر الإعلان", style="primary", callback_data=f"acomp:repost:{cid}"),
        colored_btn("🔵 تعديل العنوان", style="primary", callback_data=f"acomp:edittitle:{cid}"),
    )
    b.row(
        colored_btn("🔵 تعديل النص", style="primary", callback_data=f"acomp:editdesc:{cid}"),
        colored_btn("🔵 المشاركون واستبعادهم", style="primary", callback_data=f"acomp:parts:{cid}"),
    )
    b.row(
        colored_btn("🔵 المصوتون ومن صوّت لمن", style="primary", callback_data=f"acomp:voters:{cid}"),
        colored_btn("🔵 سجل العمليات", style="primary", callback_data=f"acomp:logs:{cid}"),
    )
    b.row(colored_btn("🔵 حذف المسابقة", style="primary", callback_data=f"acomp:delask:{cid}"))
    await cb.message.edit_text(txt, reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("acomp:togglemode:"))
async def acomp_toggle_announce_mode(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_announce_comp_winner(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    cur = c["winner_announce_mode"] or "auto"
    nxt = "manual" if cur == "auto" else "auto"
    await db.execute_write(
        "UPDATE competitions SET winner_announce_mode = ?, updated_at = ? WHERE id = ?",
        (nxt, now_ts(), cid),
    )
    label = "تلقائي من البوت" if nxt == "auto" else "يدوي من صاحب المسابقة"
    await cb.answer(f"تم ضبط إعلان الفائز على: {label}", show_alert=True)
    await acomp_view(cb, bot)


@router.callback_query(F.data.startswith("acomp:pickwin:"))
async def acomp_pick_winner_menu(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_announce_comp_winner(cb.from_user.id, c):
        await cb.answer("⛔ إعلان الفائز مخصص لصاحب المسابقة أو مالك البوت.", show_alert=True)
        return
    parts = await db.fetch_all(
        """
        SELECT * FROM competition_participants
        WHERE competition_id = ? AND is_disqualified = 0
        ORDER BY votes_count DESC, contestant_number ASC LIMIT 20
        """,
        (cid,),
    )
    if not parts:
        await cb.answer("لا يوجد مشاركون في هذه المسابقة بعد.", show_alert=True)
        return
    b = InlineKeyboardBuilder()
    for p in parts:
        b.row(
            colored_btn(
                f"🟢 إعلان فائز: #{format_comp_code(int(p['contestant_number']))} {p['display_name'][:16]} ({p['votes_count']} صوت)",
                style="success",
                callback_data=f"acomp:setwin:{cid}:{p['id']}",
            )
        )
    b.row(colored_btn("🔵 رجوع للمسابقة", style="primary", callback_data=f"acomp:view:{cid}"))
    await cb.message.edit_text(
        f"🏅 <b>اختر المتسابق لإعلانه فائزاً في المسابقة #{cid}:</b>",
        reply_markup=b.as_markup(),
        parse_mode=ParseMode.HTML,
    )
    await cb.answer()


@router.callback_query(F.data.startswith("acomp:setwin:"))
async def acomp_set_winner(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user:
        return
    parts = (cb.data or "").split(":")
    cid = int(parts[2])
    pid = int(parts[3])
    ok, info = await announce_specific_competition_winner(bot, cid, pid, cb.from_user.id)
    await cb.answer(info, show_alert=True)
    if ok:
        await acomp_view(cb, bot)


@router.callback_query(F.data.startswith("acomp:delask:"))
async def acomp_delete_ask(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🟢 تأكيد حذف المسابقة نهائياً", style="success", callback_data=f"acomp:delconfirm:{cid}"),
        colored_btn("🔵 تراجع", style="primary", callback_data=f"acomp:view:{cid}"),
    )
    await cb.message.edit_text(
        f"⚠️ <b>هل أنت متأكد من حذف المسابقة #{cid} وجميع بياناتها ومشاركيها وأصواتها؟</b>",
        reply_markup=b.as_markup(),
        parse_mode=ParseMode.HTML,
    )
    await cb.answer()


@router.callback_query(F.data.startswith("acomp:delconfirm:"))
async def acomp_delete_confirm(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    await db.cancel_scheduled_task("end_competition", cid)
    await db.execute_write("DELETE FROM competitions WHERE id = ?", (cid,))
    await db.log_admin(cb.from_user.id, "delete_competition", "competition", str(cid), "حذف المسابقة نهائياً")
    await cb.answer("تم حذف المسابقة.", show_alert=True)
    try:
        await cb.message.edit_text("🗑️ تم حذف المسابقة بنجاح.")
    except Exception:
        pass


@router.callback_query(F.data.startswith("acomp:ext:"))
async def acomp_ext_ask(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    await state.update_data(target_comp_id=cid)
    await state.set_state(AdminActionStates.extend_comp_minutes)
    await cb.message.answer("⏱️ أرسل عدد الدقائق لإضافتها إلى مدة المسابقة:")
    await cb.answer()


@router.message(AdminActionStates.extend_comp_minutes)
async def acomp_ext_save(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit() or int(txt) <= 0:
        await msg.answer("⚠️ أدخل رقماً صحيحاً موجباً.")
        return
    mins = int(txt)
    data = await state.get_data()
    cid = int(data["target_comp_id"])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if c and msg.from_user and await db.can_manage_competition(msg.from_user.id, c):
        base_end = max(now_ts(), int(c["ends_at"] or now_ts()))
        new_end = base_end + mins * 60
        await db.execute_write("UPDATE competitions SET ends_at = ?, updated_at = ? WHERE id = ?", (new_end, now_ts(), cid))
        await db.upsert_scheduled_task("end_competition", cid, new_end)
        await db.log_admin(msg.from_user.id, "extend_competition", "competition", str(cid), f"تمديد {mins} دقيقة")
        await msg.answer(f"🟢 تم تمديد المسابقة {mins} دقيقة بنجاح.")
    await state.clear()


@router.callback_query(F.data.startswith("acomp:shrt:"))
async def acomp_shrt_ask(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    await state.update_data(target_comp_id=cid)
    await state.set_state(AdminActionStates.shorten_comp_minutes)
    await cb.message.answer("⏱️ أرسل عدد الدقائق لتقصير مدة المسابقة:")
    await cb.answer()


@router.message(AdminActionStates.shorten_comp_minutes)
async def acomp_shrt_save(msg: Message, state: FSMContext, bot: Bot) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit() or int(txt) <= 0:
        await msg.answer("⚠️ أدخل رقماً صحيحاً موجباً.")
        return
    mins = int(txt)
    data = await state.get_data()
    cid = int(data["target_comp_id"])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if c and msg.from_user and await db.can_manage_competition(msg.from_user.id, c):
        cur_end = int(c["ends_at"] or now_ts())
        new_end = cur_end - mins * 60
        if new_end <= now_ts():
            await state.clear()
            await finalize_competition(bot, cid, msg.from_user.id)
            await msg.answer("🏁 انتهى وقت المسابقة بعد التقصير.")
            return
        await db.execute_write("UPDATE competitions SET ends_at = ?, updated_at = ? WHERE id = ?", (new_end, now_ts(), cid))
        await db.upsert_scheduled_task("end_competition", cid, new_end)
        await db.log_admin(msg.from_user.id, "shorten_competition", "competition", str(cid), f"تقصير {mins} دقيقة")
        await msg.answer(f"🔵 تم تقصير وقت المسابقة {mins} دقيقة.")
    await state.clear()


@router.callback_query(F.data.startswith("acomp:pause:"))
async def acomp_pause(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    await db.execute_write("UPDATE competitions SET status = 'paused', updated_at = ? WHERE id = ?", (now_ts(), cid))
    await db.log_admin(cb.from_user.id, "pause_competition", "competition", str(cid), "إيقاف مؤقت")
    await cb.answer("⏸️ تم إيقاف المسابقة مؤقتاً.", show_alert=True)
    await acomp_view(cb, bot)


@router.callback_query(F.data.startswith("acomp:resume:"))
async def acomp_resume(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    new_end = max(now_ts() + 60, int(c["ends_at"] or (now_ts() + int(c["duration_seconds"]))))
    await db.execute_write("UPDATE competitions SET status = 'active', ends_at = ?, updated_at = ? WHERE id = ?", (new_end, now_ts(), cid))
    await db.upsert_scheduled_task("end_competition", cid, new_end)
    await db.log_admin(cb.from_user.id, "resume_competition", "competition", str(cid), "استئناف المسابقة")
    await cb.answer("▶️ تم استئناف المسابقة.", show_alert=True)
    await acomp_view(cb, bot)


@router.callback_query(F.data.startswith("acomp:end:"))
async def acomp_end_now(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    ok, info = await finalize_competition(bot, cid, cb.from_user.id)
    await cb.answer(info, show_alert=True)
    if ok:
        await acomp_view(cb, bot)


@router.callback_query(F.data.startswith("acomp:repost:"))
async def acomp_repost(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    me = await bot.get_me()
    kb = InlineKeyboardBuilder()
    kb.row(colored_btn("🟢 انضم إلى المسابقة", style="success", url=f"https://t.me/{me.username}?start=joincomp_{cid}"))
    txt = f"🏆 <b>{e(c['title'])}</b>\n\n{e(c['description'])}"
    msg_id = await safe_send_channel_text(bot, c["pub_channel"], txt, kb.as_markup())
    if msg_id:
        await db.execute_write("UPDATE competitions SET announcement_msg_id = ? WHERE id = ?", (msg_id, cid))
        await db.log_admin(cb.from_user.id, "repost_competition", "competition", str(cid), "إعادة نشر إعلان المسابقة")
        await cb.answer("🟢 تم إعادة نشر إعلان المسابقة.", show_alert=True)
    else:
        await cb.answer("❌ تعذر إعادة النشر.", show_alert=True)


@router.callback_query(F.data.startswith("acomp:edittitle:"))
async def acomp_edit_title_ask(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    await state.update_data(target_comp_id=cid)
    await state.set_state(AdminActionStates.edit_comp_title)
    await cb.message.answer("✏️ أرسل العنوان الجديد للمسابقة:")
    await cb.answer()


@router.message(AdminActionStates.edit_comp_title)
async def acomp_edit_title_save(msg: Message, state: FSMContext) -> None:
    new_t = (msg.text or "").strip()
    if len(new_t) < 2:
        await msg.answer("⚠️ عنوان غير صالح.")
        return
    data = await state.get_data()
    cid = int(data["target_comp_id"])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if c and msg.from_user and await db.can_manage_competition(msg.from_user.id, c):
        await db.execute_write("UPDATE competitions SET title = ?, updated_at = ? WHERE id = ?", (new_t, now_ts(), cid))
        await db.log_admin(msg.from_user.id, "edit_comp_title", "competition", str(cid), f"العنوان الجديد: {new_t}")
        await msg.answer("🟢 تم تحديث عنوان المسابقة.")
    await state.clear()


@router.callback_query(F.data.startswith("acomp:editdesc:"))
async def acomp_edit_desc_ask(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    await state.update_data(target_comp_id=cid)
    await state.set_state(AdminActionStates.edit_comp_desc)
    await cb.message.answer("📝 أرسل النص الجديد للمسابقة:")
    await cb.answer()


@router.message(AdminActionStates.edit_comp_desc)
async def acomp_edit_desc_save(msg: Message, state: FSMContext) -> None:
    new_d = (msg.text or "").strip()
    if len(new_d) < 2:
        await msg.answer("⚠️ نص غير صالح.")
        return
    data = await state.get_data()
    cid = int(data["target_comp_id"])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if c and msg.from_user and await db.can_manage_competition(msg.from_user.id, c):
        await db.execute_write("UPDATE competitions SET description = ?, updated_at = ? WHERE id = ?", (new_d, now_ts(), cid))
        await db.log_admin(msg.from_user.id, "edit_comp_desc", "competition", str(cid), "تحديث وصف المسابقة")
        await msg.answer("🟢 تم تحديث وصف المسابقة.")
    await state.clear()


@router.callback_query(F.data.startswith("acomp:parts:"))
async def acomp_parts(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    parts = await db.fetch_all(
        "SELECT * FROM competition_participants WHERE competition_id = ? ORDER BY contestant_number ASC LIMIT 25",
        (cid,),
    )
    b = InlineKeyboardBuilder()
    lines = [f"👥 <b>مشاركو المسابقة #{cid}:</b>\n"]
    for p in parts:
        st = "🚫 مستبعد" if p["is_disqualified"] else "🟢 نشط"
        u_txt = f"@{str(p['username']).lstrip('@')}" if p["username"] else "بدون يوزر"
        p_link = clickable_user_link(int(p["user_id"]), p["display_name"])
        lines.append(
            f"• #{format_comp_code(int(p['contestant_number']))} <b>{p_link}</b> | <code>{p['user_id']}</code> | {e(u_txt)} | الأصوات: <b>{p['votes_count']}</b> | {st}"
        )
        if not p["is_disqualified"]:
            b.row(
                colored_btn(
                    f"🔵 استبعاد #{format_comp_code(int(p['contestant_number']))} {p['display_name'][:18]}",
                    style="primary",
                    callback_data=f"acomp:disq:{cid}:{p['id']}",
                )
            )
    b.row(colored_btn("🔵 رجوع للمسابقة", style="primary", callback_data=f"acomp:view:{cid}"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("acomp:disq:"))
async def acomp_disqualify(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user:
        return
    parts = (cb.data or "").split(":")
    cid = int(parts[2])
    pid = int(parts[3])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    await db.execute_write(
        "UPDATE competition_participants SET is_disqualified = 1, votes_count = 0 WHERE id = ? AND competition_id = ?",
        (pid, cid),
    )
    await db.execute_write(
        "UPDATE votes SET is_valid = 0 WHERE competition_id = ? AND participant_id = ?",
        (cid, pid),
    )
    await db.log_admin(cb.from_user.id, "disqualify_participant", "participant", str(pid), f"استبعاد مشارك في مسابقة {cid}")
    await cb.answer("تم استبعاد المشارك وتصفير أصواته.", show_alert=True)
    await acomp_parts(cb, bot)


@router.callback_query(F.data.startswith("acomp:voters:"))
async def acomp_voters(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    rows = await db.fetch_all(
        """
        SELECT v.id AS vote_id, v.voter_user_id, u.username, u.first_name,
               cp.contestant_number, cp.display_name AS part_name, cp.user_id AS part_uid
        FROM votes v
        JOIN competition_participants cp ON cp.id = v.participant_id
        LEFT JOIN users u ON u.user_id = v.voter_user_id
        WHERE v.competition_id = ? AND v.is_valid = 1
        ORDER BY v.id DESC LIMIT 20
        """,
        (cid,),
    )
    b = InlineKeyboardBuilder()
    lines = [f"🗳️ <b>سجل الأصوات (من صوّت لمن) - مسابقة #{cid}:</b>\n"]
    for r in rows:
        voter_label = r["first_name"] or f"User {r['voter_user_id']}"
        voter_link = clickable_user_link(int(r["voter_user_id"]), voter_label)
        part_link = clickable_user_link(int(r["part_uid"]), r["part_name"])
        lines.append(
            f"• <code>{r['voter_user_id']}</code> (<b>{voter_link}</b>) ➡️ #{format_comp_code(int(r['contestant_number']))} <b>{part_link}</b>"
        )
        b.row(
            colored_btn(
                f"🔵 حذف صوت #{r['vote_id']} (المصوت {r['voter_user_id']})",
                style="primary",
                callback_data=f"acomp:delvote:{cid}:{r['vote_id']}",
            )
        )
    b.row(colored_btn("🔵 رجوع للمسابقة", style="primary", callback_data=f"acomp:view:{cid}"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("acomp:delvote:"))
async def acomp_delvote(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user:
        return
    parts = (cb.data or "").split(":")
    cid = int(parts[2])
    vote_id = int(parts[3])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    ok, msg_txt, comp_id, pid = await db.admin_delete_vote(vote_id, cb.from_user.id)
    if ok and comp_id and pid and post_batcher:
        post_batcher.schedule_update(comp_id, pid)
    await cb.answer(msg_txt, show_alert=True)
    await acomp_voters(cb, bot)


@router.callback_query(F.data.startswith("acomp:logs:"))
async def acomp_logs(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid_str = (cb.data or "").split(":")[-1]
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (int(cid_str),))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    logs = await db.fetch_all(
        "SELECT * FROM admin_logs WHERE target_type = 'competition' AND target_id = ? ORDER BY id DESC LIMIT 15",
        (cid_str,),
    )
    lines = [f"📜 <b>سجل تعديلات وعمليات المسابقة #{cid_str}:</b>\n"]
    for l in logs:
        lines.append(f"• <code>{l['action']}</code> بواسطة <code>{l['actor_id']}</code>: {e(l['details'] or '')}")
    if len(lines) == 1:
        lines.append("لا توجد سجلات بعد.")
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🔵 رجوع للمسابقة", style="primary", callback_data=f"acomp:view:{cid_str}"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


# ------------------------------------------------------------------------------
# إدارة الروليت النشطة
# ------------------------------------------------------------------------------
@router.callback_query(F.data == "adm:list_rouls")
async def adm_list_rouls(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_roulettes") or not cb.message:
        return
    rouls = await db.fetch_all("SELECT * FROM roulettes WHERE status != 'draft' ORDER BY id DESC LIMIT 12")
    if not rouls:
        b = InlineKeyboardBuilder()
        b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
        await cb.message.edit_text("🌀 <b>لا توجد روليت محفوظة حالياً في البوت.</b>", reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
        await cb.answer()
        return
    b = InlineKeyboardBuilder()
    for r in rouls:
        style = "success" if r["status"] == "active" else "primary"
        b.row(
            colored_btn(
                f"🔵 [{r['status']}] {r['title'][:26]}",
                style=style,
                callback_data=f"aroul:view:{r['id']}",
            )
        )
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("🌀 <b>إدارة الروليت الحالية:</b>", reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("aroul:view:"))
async def aroul_view(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    rid = int((cb.data or "").split(":")[-1])
    r = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    if not r:
        await cb.answer("تم إنهاء هذه الروليت وحذفها من البوت مسبقاً.", show_alert=True)
        return
    if not await db.can_manage_roulette(cb.from_user.id, r):
        await cb.answer("⛔ هذه الروليت ليست لك.", show_alert=True)
        return

    p_cnt = (await db.fetch_one("SELECT COUNT(*) AS cnt FROM roulette_participants WHERE roulette_id = ? AND is_excluded = 0", (rid,)))["cnt"]  # type: ignore[index]
    max_txt = str(r["max_participants"]) if r["max_participants"] is not None else "∞"
    ts = now_ts()
    rem = max(0, int(r["ends_at"] or ts) - ts)

    txt = (
        f"🎡 <b>إدارة الروليت #{rid}</b>\n\n"
        f"• العنوان: <b>{e(r['title'])}</b>\n"
        f"• صاحب الروليت: {clickable_user_link(int(r['created_by']), str(r['created_by']))}\n"
        f"• الجائزة: <b>{e(r['prize_text'])}</b>\n"
        f"• الحالة: <code>{r['status']}</code>\n"
        f"• المشاركون: <b>{p_cnt}/{max_txt}</b> | المتبقي: <b>{format_duration_ar(rem)}</b>"
    )
    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🟢 تمديد الوقت", style="success", callback_data=f"aroul:ext:{rid}"),
        colored_btn("🟢 إنهاء والسحب الآن", style="success", callback_data=f"aroul:draw:{rid}"),
    )
    b.row(
        colored_btn("🔵 المشاركون واستبعادهم", style="primary", callback_data=f"aroul:parts:{rid}"),
        colored_btn("🔵 حذف الروليت", style="primary", callback_data=f"aroul:delask:{rid}"),
    )
    await cb.message.edit_text(txt, reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("aroul:delask:"))
async def aroul_delete_ask(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    rid = int((cb.data or "").split(":")[-1])
    r = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    if not r or not await db.can_manage_roulette(cb.from_user.id, r):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🟢 تأكيد حذف الروليت", style="success", callback_data=f"aroul:delconfirm:{rid}"),
        colored_btn("🔵 إلغاء", style="primary", callback_data=f"aroul:view:{rid}"),
    )
    await cb.message.edit_text(
        f"⚠️ <b>هل أنت متأكد من حذف الروليت #{rid} وجميع مشاركيها نهائياً؟</b>",
        reply_markup=b.as_markup(),
        parse_mode=ParseMode.HTML,
    )
    await cb.answer()


@router.callback_query(F.data.startswith("aroul:delconfirm:"))
async def aroul_delete_confirm(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    rid = int((cb.data or "").split(":")[-1])
    roul = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    if not roul or not await db.can_manage_roulette(cb.from_user.id, roul):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    if roul["announcement_msg_id"]:
        try:
            target_chat: int | str = (
                int(roul["pub_channel"]) if str(roul["pub_channel"]).lstrip("-").isdigit() else str(roul["pub_channel"])
            )
            await bot.delete_message(chat_id=target_chat, message_id=int(roul["announcement_msg_id"]))
        except Exception:
            pass

    ok, info = await db.delete_roulette_completely(rid, cb.from_user.id)
    await cb.answer(info, show_alert=True)
    if ok:
        try:
            await cb.message.edit_text("🗑️ تم حذف الروليت بنجاح.")
        except Exception:
            pass


@router.callback_query(F.data.startswith("aroul:ext:"))
async def aroul_ext_ask(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    rid = int((cb.data or "").split(":")[-1])
    r = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    if not r or not await db.can_manage_roulette(cb.from_user.id, r):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    await state.update_data(target_roul_id=rid)
    await state.set_state(AdminActionStates.extend_roulette_minutes)
    await cb.message.answer("⏱️ أرسل عدد الدقائق لتمديد الروليت:")
    await cb.answer()


@router.message(AdminActionStates.extend_roulette_minutes)
async def aroul_ext_save(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit() or int(txt) <= 0:
        await msg.answer("⚠️ أدخل رقماً صحيحاً موجباً.")
        return
    mins = int(txt)
    data = await state.get_data()
    rid = int(data["target_roul_id"])
    r = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    if r and msg.from_user and await db.can_manage_roulette(msg.from_user.id, r):
        new_end = max(now_ts(), int(r["ends_at"] or now_ts())) + mins * 60
        await db.execute_write("UPDATE roulettes SET ends_at = ?, status = 'active', updated_at = ? WHERE id = ?", (new_end, now_ts(), rid))
        await db.upsert_scheduled_task("end_roulette", rid, new_end)
        await db.log_admin(msg.from_user.id, "extend_roulette", "roulette", str(rid), f"تمديد {mins} دقيقة")
        await msg.answer(f"🟢 تم تمديد الروليت {mins} دقيقة.")
    await state.clear()


@router.callback_query(F.data.startswith("aroul:draw:"))
async def aroul_draw_now(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    rid = int((cb.data or "").split(":")[-1])
    r = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    if not r or not await db.can_manage_roulette(cb.from_user.id, r):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    ok, info = await run_roulette_draw(bot, rid, cb.from_user.id, is_reroll=False)
    await cb.answer(info, show_alert=True)
    if ok:
        try:
            await cb.message.edit_text("🏁 تم إعلان الفائز وحذف الروليت من البوت بنجاح.")
        except Exception:
            pass


@router.callback_query(F.data.startswith("aroul:parts:"))
async def aroul_parts(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    rid = int((cb.data or "").split(":")[-1])
    r = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    if not r or not await db.can_manage_roulette(cb.from_user.id, r):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    parts = await db.fetch_all("SELECT * FROM roulette_participants WHERE roulette_id = ? ORDER BY id ASC LIMIT 25", (rid,))
    b = InlineKeyboardBuilder()
    lines = [f"👥 <b>مشاركو الروليت #{rid}:</b>\n"]
    for p in parts:
        st = "🚫 مستبعد" if p["is_excluded"] else "🟢 نشط"
        u_txt = f"@{str(p['username']).lstrip('@')}" if p["username"] else "بدون يوزر"
        p_link = clickable_user_link(int(p["user_id"]), p["display_name"])
        lines.append(f"• <code>{p['user_id']}</code> <b>{p_link}</b> | {e(u_txt)} | {st}")
        if not p["is_excluded"]:
            b.row(colored_btn(f"🔵 استبعاد {p['display_name'][:20]}", style="primary", callback_data=f"aroul:excl:{rid}:{p['id']}"))
    b.row(colored_btn("🔵 رجوع للروليت", style="primary", callback_data=f"aroul:view:{rid}"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("aroul:excl:"))
async def aroul_exclude(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user:
        return
    parts = (cb.data or "").split(":")
    rid = int(parts[2])
    pid = int(parts[3])
    r = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    if not r or not await db.can_manage_roulette(cb.from_user.id, r):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    await db.execute_write("UPDATE roulette_participants SET is_excluded = 1 WHERE id = ? AND roulette_id = ?", (pid, rid))
    await refresh_roulette_announcement_post(bot, rid)
    await db.log_admin(cb.from_user.id, "exclude_roulette_participant", "roulette_participant", str(pid), f"استبعاد من روليت {rid}")
    await cb.answer("تم استبعاد المشارك.", show_alert=True)
    await aroul_parts(cb, bot)


# ------------------------------------------------------------------------------
# إدارة القنوات والمجموعات، المشرفين، الحظر، الصيانة، الإحصائيات، السجلات، البث
# ------------------------------------------------------------------------------
@router.callback_query(F.data == "adm:channels")
async def adm_channels(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_channels") or not cb.message:
        return
    chs = await db.fetch_all("SELECT * FROM required_channels ORDER BY id ASC")
    grs = await db.fetch_all("SELECT * FROM required_groups ORDER BY id ASC")
    fsub_on = await db.get_setting("global_force_sub", "1") == "1"

    lines = [
        "📢 <b>إدارة قنوات ومجموعات الاشتراك الإجباري</b>",
        f"الحالة العامة: <b>{'🟢 مفعّل' if fsub_on else '🔵 معطّل'}</b>\n",
        "<b>القنوات:</b>",
    ]
    for c in chs:
        lines.append(f"• [{c['id']}] <b>{e(c['title'])}</b> (<code>{e(c['chat_id'])}</code>) - {'🟢' if c['is_active'] else '⚪'}")
    if not chs:
        lines.append("• لا توجد قنوات مضافة.")

    lines.append("\n<b>المجموعات:</b>")
    for g in grs:
        lines.append(f"• [{g['id']}] <b>{e(g['title'])}</b> (<code>{e(g['chat_id'])}</code>) - {'🟢' if g['is_active'] else '⚪'}")
    if not grs:
        lines.append("• لا توجد مجموعات مضافة.")

    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🟢 إضافة قناة", style="success", callback_data="ach:add_ch"),
        colored_btn("🔵 إضافة مجموعة", style="primary", callback_data="ach:add_gr"),
    )
    for c in chs:
        b.row(colored_btn(f"🔵 حذف قناة: {c['title'][:22]}", style="primary", callback_data=f"ach:del_ch:{c['id']}"))
    for g in grs:
        b.row(colored_btn(f"🔵 حذف مجموعة: {g['title'][:22]}", style="primary", callback_data=f"ach:del_gr:{g['id']}"))
    b.row(colored_btn("🟢 تبديل تفعيل الاشتراك الإجباري", style="success", callback_data="ach:toggle_global"))
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "ach:toggle_global")
async def ach_toggle_global(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_channels"):
        return
    cur = await db.get_setting("global_force_sub", "1")
    nxt = "0" if cur == "1" else "1"
    await db.set_setting("global_force_sub", nxt)
    await db.log_admin(cb.from_user.id, "toggle_force_sub", "settings", "global_force_sub", f"الحالة الجديدة: {nxt}")  # type: ignore[arg-type]
    await cb.answer("تم تحديث حالة الاشتراك الإجباري.", show_alert=True)
    await adm_channels(cb)


@router.callback_query(F.data == "ach:add_ch")
async def ach_add_ch_ask(cb: CallbackQuery, state: FSMContext) -> None:
    if not await require_bot_admin(cb, "can_manage_channels") or not cb.message:
        return
    await state.set_state(AdminActionStates.add_channel_ref)
    await cb.message.answer(
        "📢 أرسل معرف القناة (مثال: <code>@channel</code> أو <code>-1001234567890</code>):\nتأكد أن البوت مشرف فيها.",
        parse_mode=ParseMode.HTML,
    )
    await cb.answer()


@router.message(AdminActionStates.add_channel_ref)
async def ach_add_ch_ref(msg: Message, state: FSMContext, bot: Bot) -> None:
    chat_ref, default_title, inv_link = normalize_channel_input((msg.text or "").strip())
    ok, reason, detected_link, detected_title = await verify_bot_is_admin_in_channel(bot, chat_ref)
    if not ok:
        await msg.answer(f"❌ تنبيه: {e(reason)}\nأعد إرسال المعرف بعد رفع البوت كمشرف:", parse_mode=ParseMode.HTML)
        return
    final_title = detected_title or default_title
    await db.execute_write(
        """
        INSERT INTO required_channels (chat_id, title, invite_link, is_active, created_at)
        VALUES (?, ?, ?, 1, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            title = excluded.title,
            invite_link = COALESCE(excluded.invite_link, required_channels.invite_link),
            is_active = 1
        """,
        (chat_ref, final_title, detected_link or inv_link, now_ts()),
    )
    await db.log_admin(msg.from_user.id, "add_req_channel", "channel", chat_ref, f"إضافة قناة {final_title}")  # type: ignore[union-attr]
    await state.clear()
    await msg.answer(f"🟢 تم إضافة القناة <b>{e(final_title)}</b> بنجاح.", parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "ach:add_gr")
async def ach_add_gr_ask(cb: CallbackQuery, state: FSMContext) -> None:
    if not await require_bot_admin(cb, "can_manage_channels") or not cb.message:
        return
    await state.set_state(AdminActionStates.add_group_ref)
    await cb.message.answer("👥 أرسل معرف المجموعة (مثال: <code>-1001234567890</code> أو <code>@group</code>):")
    await cb.answer()


@router.message(AdminActionStates.add_group_ref)
async def ach_add_gr_ref(msg: Message, state: FSMContext, bot: Bot) -> None:
    chat_ref, default_title, inv_link = normalize_channel_input((msg.text or "").strip())
    ok, reason, detected_link, detected_title = await verify_bot_is_admin_in_channel(bot, chat_ref)
    if not ok:
        await msg.answer(f"❌ تنبيه: {e(reason)}\nأعد إرسال معرف المجموعة:", parse_mode=ParseMode.HTML)
        return
    final_title = detected_title or default_title
    await db.execute_write(
        """
        INSERT INTO required_groups (chat_id, title, invite_link, is_active, created_at)
        VALUES (?, ?, ?, 1, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            title = excluded.title,
            invite_link = COALESCE(excluded.invite_link, required_groups.invite_link),
            is_active = 1
        """,
        (chat_ref, final_title, detected_link or inv_link, now_ts()),
    )
    await db.log_admin(msg.from_user.id, "add_req_group", "group", chat_ref, f"إضافة مجموعة {final_title}")  # type: ignore[union-attr]
    await state.clear()
    await msg.answer(f"🟢 تم إضافة المجموعة <b>{e(final_title)}</b> بنجاح.", parse_mode=ParseMode.HTML)


@router.callback_query(F.data.startswith("ach:del_ch:"))
async def ach_del_ch(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_channels"):
        return
    cid = int((cb.data or "").split(":")[-1])
    await db.execute_write("DELETE FROM required_channels WHERE id = ?", (cid,))
    await db.log_admin(cb.from_user.id, "del_req_channel", "channel", str(cid), "حذف قناة")  # type: ignore[arg-type]
    await cb.answer("تم حذف القناة.", show_alert=True)
    await adm_channels(cb)


@router.callback_query(F.data.startswith("ach:del_gr:"))
async def ach_del_gr(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_channels"):
        return
    gid = int((cb.data or "").split(":")[-1])
    await db.execute_write("DELETE FROM required_groups WHERE id = ?", (gid,))
    await db.log_admin(cb.from_user.id, "del_req_group", "group", str(gid), "حذف مجموعة")  # type: ignore[arg-type]
    await cb.answer("تم حذف المجموعة.", show_alert=True)
    await adm_channels(cb)


@router.callback_query(F.data == "adm:admins")
async def adm_admins_menu(cb: CallbackQuery) -> None:
    adm = await require_bot_admin(cb)
    if not adm or not cb.message:
        return
    rows = await db.fetch_all("SELECT * FROM admins ORDER BY user_id ASC")
    lines = ["👮 <b>قائمة المشرفين:</b>\n"]
    b = InlineKeyboardBuilder()
    for r in rows:
        lines.append(f"• <code>{r['user_id']}</code> — رتبة: <b>{r['role']}</b>")
        if r["user_id"] != OWNER_ID and adm["role"] == "owner":
            b.row(colored_btn(f"🔵 إزالة المشرف {r['user_id']}", style="primary", callback_data=f"aadm:rm:{r['user_id']}"))
    if adm["role"] == "owner":
        b.row(colored_btn("🟢 إضافة مشرف جديد", style="success", callback_data="aadm:add"))
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "aadm:add")
async def aadm_add_ask(cb: CallbackQuery, state: FSMContext) -> None:
    adm = await require_bot_admin(cb)
    if not adm or adm["role"] != "owner" or not cb.message:
        await cb.answer("المالك الأساسي فقط يمكنه إضافة مشرفين.", show_alert=True)
        return
    await state.set_state(AdminActionStates.add_admin_id)
    await cb.message.answer("👤 أرسل <b>User ID</b> للمستخدم المراد تعيينه مشرفاً:", parse_mode=ParseMode.HTML)
    await cb.answer()


@router.message(AdminActionStates.add_admin_id)
async def aadm_add_save(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit():
        await msg.answer("⚠️ أدخل معرفاً رقمياً صحيحاً.")
        return
    uid = int(txt)
    ts = now_ts()
    await db.execute_write(
        "INSERT OR IGNORE INTO users (user_id, username, first_name, last_name, created_at, last_seen_at) VALUES (?, '', 'مشرف', '', ?, ?)",
        (uid, ts, ts),
    )
    await db.execute_write(
        """
        INSERT INTO admins (user_id, role, can_manage_competitions, can_manage_roulettes, can_manage_channels, can_manage_votes, can_ban_users, added_by, created_at)
        VALUES (?, 'moderator', 1, 1, 1, 1, 1, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET role = 'moderator'
        """,
        (uid, msg.from_user.id, ts),  # type: ignore[union-attr]
    )
    await db.log_admin(msg.from_user.id, "add_admin", "user", str(uid), "تعيين مشرف")  # type: ignore[union-attr]
    await state.clear()
    await msg.answer(f"🟢 تم تعيين المستخدم <code>{uid}</code> مشرفاً.", parse_mode=ParseMode.HTML)


@router.callback_query(F.data.startswith("aadm:rm:"))
async def aadm_rm(cb: CallbackQuery) -> None:
    adm = await require_bot_admin(cb)
    if not adm or adm["role"] != "owner":
        return
    uid = int((cb.data or "").split(":")[-1])
    if uid == OWNER_ID:
        await cb.answer("لا يمكن إزالة المالك.", show_alert=True)
        return
    await db.execute_write("DELETE FROM admins WHERE user_id = ?", (uid,))
    await db.log_admin(cb.from_user.id, "remove_admin", "user", str(uid), "إزالة مشرف")  # type: ignore[arg-type]
    await cb.answer("تمت إزالة المشرف.", show_alert=True)
    await adm_admins_menu(cb)


@router.callback_query(F.data == "adm:bans")
async def adm_bans_menu(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_ban_users") or not cb.message:
        return
    bans = await db.fetch_all("SELECT * FROM banned_users ORDER BY banned_at DESC LIMIT 15")
    lines = ["🚫 <b>قائمة المحظورين:</b>\n"]
    for b_row in bans:
        lines.append(f"• <code>{b_row['user_id']}</code> — السبب: {e(b_row['reason'] or 'غير محدد')}")
    if len(lines) == 1:
        lines.append("لا يوجد مستخدمون محظورون حالياً.")
    kb = InlineKeyboardBuilder()
    kb.row(
        colored_btn("🔵 حظر مستخدم", style="primary", callback_data="aban:ban"),
        colored_btn("🟢 إلغاء حظر مستخدم", style="success", callback_data="aban:unban"),
    )
    kb.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("\n".join(lines), reply_markup=kb.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "aban:ban")
async def aban_ask_id(cb: CallbackQuery, state: FSMContext) -> None:
    if not await require_bot_admin(cb, "can_ban_users") or not cb.message:
        return
    await state.set_state(AdminActionStates.ban_user_id)
    await cb.message.answer("🚫 أرسل <b>User ID</b> للمستخدم المراد حظره:", parse_mode=ParseMode.HTML)
    await cb.answer()


@router.message(AdminActionStates.ban_user_id)
async def aban_recv_id(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit():
        await msg.answer("⚠️ أدخل رقماً صحيحاً.")
        return
    await state.update_data(ban_uid=int(txt))
    await state.set_state(AdminActionStates.ban_reason)
    await msg.answer("📝 أرسل سبب الحظر:")


@router.message(AdminActionStates.ban_reason)
async def aban_recv_reason(msg: Message, state: FSMContext) -> None:
    data = await state.get_data()
    uid = int(data["ban_uid"])
    reason = (msg.text or "").strip() or "مخالفة قواعد المسابقات والروليت"
    ok, info = await db.ban_user(uid, msg.from_user.id, reason)  # type: ignore[union-attr]
    await state.clear()
    await msg.answer(f"🟢 {info}" if ok else f"⚠️ {info}")


@router.callback_query(F.data == "aban:unban")
async def aban_unban_ask(cb: CallbackQuery, state: FSMContext) -> None:
    if not await require_bot_admin(cb, "can_ban_users") or not cb.message:
        return
    await state.set_state(AdminActionStates.unban_user_id)
    await cb.message.answer("🟢 أرسل <b>User ID</b> لإلغاء الحظر عنه:", parse_mode=ParseMode.HTML)
    await cb.answer()


@router.message(AdminActionStates.unban_user_id)
async def aban_unban_save(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit():
        await msg.answer("⚠️ أدخل رقماً صحيحاً.")
        return
    ok, info = await db.unban_user(int(txt), msg.from_user.id)  # type: ignore[union-attr]
    await state.clear()
    await msg.answer(f"🟢 {info}")


@router.callback_query(F.data == "adm:maintenance")
async def adm_maintenance(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb) or not cb.message:
        return
    cur = await db.get_setting("maintenance_mode", "0")
    nxt = "0" if cur == "1" else "1"
    await db.set_setting("maintenance_mode", nxt)
    await db.log_admin(cb.from_user.id, "toggle_maintenance", "settings", "maintenance_mode", f"وضع الصيانة={nxt}")  # type: ignore[arg-type]
    state_label = "🟢 مفعّل الآن" if nxt == "1" else "🔵 متوقف (البوت يعمل طبيعياً)"
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🟢 تبديل الحالة مجدداً", style="success", callback_data="adm:maintenance"))
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text(f"🔧 <b>وضع الصيانة</b>\nالحالة الحالية: <b>{state_label}</b>", reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer("تم تحديث وضع الصيانة.", show_alert=True)


@router.callback_query(F.data == "adm:settings")
async def adm_settings(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb) or not cb.message:
        return
    fsub = await db.get_setting("global_force_sub", "1")
    cap = await db.get_setting("global_captcha", "1")
    maint = await db.get_setting("maintenance_mode", "0")
    txt = (
        "⚙️ <b>إعدادات البوت العامة</b>\n\n"
        f"• الاشتراك الإجباري: <b>{'🟢 مفعّل' if fsub == '1' else '🔵 معطّل'}</b>\n"
        f"• التحقق البشري: <b>{'🟢 مفعّل' if cap == '1' else '🔵 معطّل'}</b>\n"
        f"• وضع الصيانة: <b>{'🟢 مفعّل' if maint == '1' else '🔵 معطّل'}</b>"
    )
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🟢 تبديل التحقق البشري", style="success", callback_data="aset:toggle_cap"))
    b.row(colored_btn("🔵 تبديل الاشتراك الإجباري", style="primary", callback_data="ach:toggle_global"))
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text(txt, reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "aset:toggle_cap")
async def aset_toggle_cap(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb):
        return
    cur = await db.get_setting("global_captcha", "1")
    nxt = "0" if cur == "1" else "1"
    await db.set_setting("global_captcha", nxt)
    await db.log_admin(cb.from_user.id, "toggle_global_captcha", "settings", "global_captcha", f"الحالة={nxt}")  # type: ignore[arg-type]
    await cb.answer("تم تحديث إعداد التحقق البشري.", show_alert=True)
    await adm_settings(cb)


@router.callback_query(F.data == "adm:stats")
async def adm_stats(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb) or not cb.message:
        return
    u_cnt = (await db.fetch_one("SELECT COUNT(*) AS c FROM users"))["c"]  # type: ignore[index]
    c_tot = (await db.fetch_one("SELECT COUNT(*) AS c FROM competitions WHERE status != 'draft'"))["c"]  # type: ignore[index]
    c_act = (await db.fetch_one("SELECT COUNT(*) AS c FROM competitions WHERE status = 'active'"))["c"]  # type: ignore[index]
    c_end = (await db.fetch_one("SELECT COUNT(*) AS c FROM competitions WHERE status = 'ended'"))["c"]  # type: ignore[index]
    r_act = (await db.fetch_one("SELECT COUNT(*) AS c FROM roulettes WHERE status = 'active'"))["c"]  # type: ignore[index]
    v_tot = (await db.fetch_one("SELECT COUNT(*) AS c FROM votes WHERE is_valid = 1"))["c"]  # type: ignore[index]
    r_part = (await db.fetch_one("SELECT COUNT(*) AS c FROM roulette_participants WHERE is_excluded = 0"))["c"]  # type: ignore[index]
    ver_ok = (await db.fetch_one("SELECT COUNT(*) AS c FROM verification_sessions WHERE status = 'passed'"))["c"]  # type: ignore[index]
    bans = (await db.fetch_one("SELECT COUNT(*) AS c FROM banned_users"))["c"]  # type: ignore[index]

    txt = (
        "📈 <b>التقرير الإحصائي الشامل</b>\n\n"
        f"• إجمالي المستخدمين: <b>{u_cnt}</b>\n"
        f"• الروليت النشطة: <b>{r_act}</b>\n"
        f"• إجمالي المسابقات: <b>{c_tot}</b>\n"
        f"• المسابقات النشطة: <b>{c_act}</b>\n"
        f"• المسابقات المنتهية: <b>{c_end}</b>\n"
        f"• إجمالي التصويتات: <b>{v_tot}</b>\n"
        f"• المشاركات في الروليت النشطة: <b>{r_part}</b>\n"
        f"• مرات التحقق الناجح: <b>{ver_ok}</b>\n"
        f"• عدد الحسابات المحظورة: <b>{bans}</b>"
    )
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text(txt, reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "adm:past_winners")
async def adm_past_winners(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb) or not cb.message:
        return
    comps = await db.fetch_all(
        "SELECT id, title, winners_summary FROM competitions WHERE status = 'ended' ORDER BY id DESC LIMIT 10"
    )
    lines = ["🏅 <b>الفائزون السابقون (المسابقات المنتهية):</b>\n"]
    for c in comps:
        lines.append(f"• {e(c['title'])}: <b>{e(c['winners_summary'] or '-')}</b>")
    if len(lines) == 1:
        lines.append("• لا توجد مسابقات منتهية بعد.")

    b = InlineKeyboardBuilder()
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "adm:participants")
async def adm_participants_overview(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb) or not cb.message:
        return
    c_p = (await db.fetch_one("SELECT COUNT(*) AS c FROM competition_participants"))["c"]  # type: ignore[index]
    r_p = (await db.fetch_one("SELECT COUNT(*) AS c FROM roulette_participants"))["c"]  # type: ignore[index]
    txt = (
        "👥 <b>إدارة المشاركين</b>\n\n"
        f"• إجمالي مسجلي المسابقات: <b>{c_p}</b>\n"
        f"• مشاركو الروليت النشطة حالياً: <b>{r_p}</b>\n\n"
        "اختر المسابقة أو الروليت لعرض الأسماء والأيدي واليوزرات وإدارة المشاركين:"
    )
    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🟢 المسابقات", style="success", callback_data="adm:list_comps"),
        colored_btn("🔵 الروليت", style="primary", callback_data="adm:list_rouls"),
    )
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text(txt, reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "adm:votes")
async def adm_votes_overview(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_votes") or not cb.message:
        return
    comps = await db.fetch_all("SELECT id, title FROM competitions WHERE status != 'draft' ORDER BY id DESC LIMIT 10")
    b = InlineKeyboardBuilder()
    for c in comps:
        b.row(colored_btn(f"🔵 أصوات: {c['title'][:28]}", style="primary", callback_data=f"acomp:voters:{c['id']}"))
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("🗳️ <b>إدارة الأصوات — اختر مسابقة:</b>", reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "adm:logs")
async def adm_logs_view(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb) or not cb.message:
        return
    logs = await db.fetch_all("SELECT * FROM admin_logs ORDER BY id DESC LIMIT 20")
    lines = ["📜 <b>سجل العمليات الإدارية والحساسة:</b>\n"]
    for l in logs:
        lines.append(f"• [<code>{l['id']}</code>] <code>{l['actor_id']}</code> → <b>{e(l['action'])}</b> ({e(l['target_type'] or '')}:{e(l['target_id'] or '')}) — {e(l['details'] or '')}")
    if len(lines) == 1:
        lines.append("لا توجد سجلات بعد.")
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "adm:broadcast")
async def adm_broadcast_ask(cb: CallbackQuery, state: FSMContext) -> None:
    adm = await require_bot_admin(cb)
    if not adm or adm["role"] != "owner" or not cb.message:
        await cb.answer("المالك الأساسي فقط.", show_alert=True)
        return
    await state.set_state(AdminActionStates.broadcast_msg)
    await cb.message.answer("📣 أرسل نص الرسالة المراد بثها لجميع المستخدمين:")
    await cb.answer()


@router.message(AdminActionStates.broadcast_msg)
async def adm_broadcast_send(msg: Message, state: FSMContext, bot: Bot) -> None:
    txt = (msg.text or "").strip()
    await state.clear()
    if not txt:
        await msg.answer("⚠️ الرسالة فارغة.")
        return
    users = await db.fetch_all("SELECT user_id FROM users WHERE is_banned = 0")
    sent_ok = 0
    for u in users:
        try:
            await bot.send_message(chat_id=int(u["user_id"]), text=f"📣 <b>إعلان من إدارة NOVA ROULETTE</b>\n\n{e(txt)}", parse_mode=ParseMode.HTML)
            sent_ok += 1
            await asyncio.sleep(0.05)
        except Exception:
            continue
    await db.log_admin(msg.from_user.id, "broadcast", "users", "all", f"تم الإرسال إلى {sent_ok} مستخدم")  # type: ignore[union-attr]
    await msg.answer(f"🟢 اكتمل البث: تم إرسال الرسالة إلى <b>{sent_ok}</b> مستخدم.", parse_mode=ParseMode.HTML)


@router.message(Command("panel"))
async def cmd_panel(msg: Message, state: FSMContext) -> None:
    await open_admin_panel_msg(msg, state)


# ==============================================================================
# نقطة التشغيل الرئيسية (Lifecycle)
# ==============================================================================
async def main() -> None:
    global post_batcher, scheduler

    if not BOT_TOKEN or BOT_TOKEN == "ضع_توكن_البوت_هنا":
        raise RuntimeError("يرجى تعيين BOT_TOKEN الصحيح قبل تشغيل البوت.")

    await db.connect()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    post_batcher = PostUpdateBatcher(bot)
    scheduler = TaskScheduler(bot)

    await post_batcher.start()
    await scheduler.start()

    logger.info("NOVA ROULETTE is starting polling...")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        logger.info("Shutting down NOVA ROULETTE...")
        if scheduler:
            await scheduler.stop()
        if post_batcher:
            await post_batcher.stop()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot stopped.")
