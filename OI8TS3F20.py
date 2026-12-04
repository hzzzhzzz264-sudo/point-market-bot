import asyncio
import html
import logging
import os
import re
import secrets
import sqlite3
import string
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
    ChatMemberUpdated,
    CopyTextButton,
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
BOT_TOKEN = os.getenv("BOT_TOKEN") or "9234002930:AAGkbgfpe-1tZrw-nUTEB1d-nWx0KTwHZXw"
OWNER_ID = int(os.getenv("OWNER_ID") or "9130883516")
DB_PATH = os.getenv("DB_PATH") or "nova_roulette.db"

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
SUB_AUDIT_INTERVAL = 25.0
FANCY_CODE_CHARS = string.ascii_letters + string.digits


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


def generate_fancy_comp_code(length: int = 7) -> str:
    first_char = secrets.choice(string.ascii_uppercase)
    rest = "".join(secrets.choice(FANCY_CODE_CHARS) for _ in range(max(1, length - 1)))
    return f"{first_char}{rest}"


def format_comp_code(code_or_num: Any) -> str:
    if isinstance(code_or_num, int):
        return f"{code_or_num:03d}"
    return str(code_or_num).strip()


def get_participant_code(part: sqlite3.Row | dict[str, Any]) -> str:
    code = part["contestant_code"] if isinstance(part, sqlite3.Row) else part.get("contestant_code")
    if code:
        return str(code)
    num = part["contestant_number"] if isinstance(part, sqlite3.Row) else part.get("contestant_number", 0)
    return format_comp_code(int(num or 0))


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


def channel_target_from_ref(chat_ref: str) -> int | str:
    s = str(chat_ref).strip()
    if s.lstrip("-").isdigit():
        return int(s)
    return s if s.startswith("@") else f"@{s}"


def colored_btn(
    text: str,
    style: str = "primary",
    callback_data: Optional[str] = None,
    url: Optional[str] = None,
    copy_text: Optional[str] = None,
) -> InlineKeyboardButton:
    kwargs: dict[str, Any] = {"text": text}
    if copy_text is not None:
        try:
            kwargs["copy_text"] = CopyTextButton(text=copy_text)
        except Exception:
            if url:
                kwargs["url"] = url
    elif url:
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
    winners_count = State()
    allow_repeat_winner = State()
    join_req_choice = State()
    join_req_channel = State()
    join_req_group = State()
    join_req_vote_code = State()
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

    def _generate_unique_code_sync(self, length: int = 7) -> str:
        assert self._conn is not None
        for _ in range(100):
            candidate = generate_fancy_comp_code(length=length)
            dup = self._conn.execute(
                "SELECT 1 FROM competition_participants WHERE contestant_code = ?",
                (candidate,),
            ).fetchone()
            if not dup:
                return candidate
        return f"{generate_fancy_comp_code(5)}{secrets.randbelow(900) + 100}"

    def _migrate_schema(self) -> None:
        assert self._conn is not None
        self._ensure_column("competition_participants", "contestant_code", "TEXT")
        self._ensure_column("competition_participants", "username", "TEXT")
        self._ensure_column("competition_participants", "post_msg_id", "INTEGER")
        self._ensure_column("competition_participants", "votes_count", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("competition_participants", "is_disqualified", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("roulette_participants", "username", "TEXT")
        self._ensure_column("roulette_participants", "is_excluded", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("roulette_winners", "username", "TEXT")
        self._ensure_column("roulettes", "require_vote_code", "TEXT")
        self._ensure_column("roulettes", "require_channel", "TEXT")
        self._ensure_column("roulettes", "require_channel_url", "TEXT")
        self._ensure_column("roulettes", "require_group", "TEXT")
        self._ensure_column("roulettes", "require_group_url", "TEXT")
        self._ensure_column("competitions", "winner_announce_mode", "TEXT NOT NULL DEFAULT 'auto'")
        self._ensure_column("competitions", "pub_chat_id", "INTEGER")
        self._ensure_column("votes", "invalid_reason", "TEXT")

        missing_rows = self._conn.execute(
            "SELECT id FROM competition_participants WHERE contestant_code IS NULL OR contestant_code = ''"
        ).fetchall()
        for r in missing_rows:
            unique_code = self._generate_unique_code_sync(length=7)
            self._conn.execute(
                "UPDATE competition_participants SET contestant_code = ? WHERE id = ?",
                (unique_code, int(r["id"])),
            )

        self._conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_comp_part_code
            ON competition_participants(contestant_code)
            WHERE contestant_code IS NOT NULL
            """
        )
        self._conn.execute("DELETE FROM scheduled_tasks WHERE task_type = 'end_roulette'")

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
                pub_chat_id INTEGER,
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
                contestant_code TEXT,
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
                invalid_reason TEXT,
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
                duration_seconds INTEGER NOT NULL DEFAULT 0,
                started_at INTEGER,
                ends_at INTEGER,
                winners_count INTEGER NOT NULL DEFAULT 1,
                max_participants INTEGER,
                draw_method TEXT NOT NULL DEFAULT 'auto',
                allow_repeat_winner INTEGER NOT NULL DEFAULT 0,
                require_vote_code TEXT,
                require_channel TEXT,
                require_channel_url TEXT,
                require_group TEXT,
                require_group_url TEXT,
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
                won_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS verification_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                purpose TEXT NOT NULL,
                target_id INTEGER,
                extra_id TEXT,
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
            CREATE INDEX IF NOT EXISTS idx_votes_voter ON votes(voter_user_id, is_valid);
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

    async def get_admin_row(self, user_id: int) -> Optional[dict[str, Any] | sqlite3.Row]:
        if user_id == OWNER_ID:
            return {
                "user_id": OWNER_ID,
                "role": "owner",
                "can_manage_competitions": 1,
                "can_manage_roulettes": 1,
                "can_manage_channels": 1,
                "can_manage_votes": 1,
                "can_ban_users": 1,
            }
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

    async def is_banned(self, user_id: int) -> Optional[dict[str, Any] | sqlite3.Row]:
        if user_id == OWNER_ID:
            return None
        row = await self.fetch_one("SELECT * FROM banned_users WHERE user_id = ?", (user_id,))
        if row:
            return row
        u = await self.fetch_one("SELECT is_banned FROM users WHERE user_id = ?", (user_id,))
        if u and u["is_banned"]:
            return {"user_id": user_id, "reason": "محظور من الإدارة"}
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

    async def find_participant_by_code(self, code_key: str) -> Optional[sqlite3.Row]:
        cleaned = str(code_key).strip()
        if not cleaned:
            return None
        row = await self.fetch_one(
            """
            SELECT cp.*, c.title AS comp_title, c.status AS comp_status
            FROM competition_participants cp
            JOIN competitions c ON c.id = cp.competition_id
            WHERE cp.contestant_code = ? AND cp.is_disqualified = 0
            ORDER BY cp.id DESC LIMIT 1
            """,
            (cleaned,),
        )
        if row:
            return row
        if cleaned.isdigit():
            return await self.fetch_one(
                """
                SELECT cp.*, c.title AS comp_title, c.status AS comp_status
                FROM competition_participants cp
                JOIN competitions c ON c.id = cp.competition_id
                WHERE cp.contestant_number = ? AND cp.is_disqualified = 0
                ORDER BY cp.id DESC LIMIT 1
                """,
                (int(cleaned),),
            )
        return None

    async def check_vote_condition_satisfied(self, user_id: int, vote_code: str) -> tuple[bool, str, Optional[sqlite3.Row]]:
        part = await self.find_participant_by_code(vote_code)
        if not part:
            return False, "شرط التصويت غير متاح حالياً.", None
        if part["comp_status"] != "active":
            return False, "المسابقة المرتبطة بشرط التصويت غير نشطة حالياً.", part

        vote_row = await self.fetch_one(
            """
            SELECT id FROM votes
            WHERE competition_id = ? AND voter_user_id = ? AND participant_id = ? AND is_valid = 1
            """,
            (int(part["competition_id"]), user_id, int(part["id"])),
        )
        if vote_row:
            return True, "تم التحقق من التصويت.", part
        return False, "لم تقم بالتصويت المطلوب للمشاركة بعد.", part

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

                fancy_code = self._generate_unique_code_sync(length=7)

                self._conn.execute(
                    """
                    INSERT INTO competition_participants (
                        competition_id, user_id, contestant_number, contestant_code,
                        display_name, username, votes_count, is_disqualified, joined_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?)
                    """,
                    (competition_id, user_id, next_num, fancy_code, display_name, clean_uname, ts),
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

                if int(part["user_id"]) == int(voter_user_id):
                    return {
                        "ok": False,
                        "code": "self_vote_forbidden",
                        "msg": "لا يمكنك التصويت لنفسك في المسابقة!",
                    }

                part_code = get_participant_code(part)
                existing_vote = self._conn.execute(
                    "SELECT * FROM votes WHERE competition_id = ? AND voter_user_id = ?",
                    (competition_id, voter_user_id),
                ).fetchone()

                affected_part_ids: set[int] = set()

                if existing_vote:
                    if existing_vote["is_valid"] == 0:
                        reason = existing_vote["invalid_reason"] or ""
                        if reason == "left_channel":
                            return {
                                "ok": False,
                                "code": "vote_revoked_left",
                                "msg": "تم خصم صوتك سابقاً لأنك غادرت قناة المسابقة، ولا يمكنك التصويت مجدداً في هذه المسابقة.",
                            }
                        return {
                            "ok": False,
                            "code": "vote_revoked",
                            "msg": "تم إلغاء صوتك السابق في هذه المسابقة.",
                        }
                    if existing_vote["participant_id"] == participant_id:
                        return {
                            "ok": False,
                            "code": "already_voted_same",
                            "msg": f"لقد صوّت بالفعل للمتسابق #{part_code} ({part['display_name']}).",
                        }
                    if not comp["allow_vote_change"]:
                        old_part = self._conn.execute(
                            "SELECT contestant_number, contestant_code, display_name FROM competition_participants WHERE id = ?",
                            (existing_vote["participant_id"],),
                        ).fetchone()
                        old_label = (
                            f"#{get_participant_code(old_part)} ({old_part['display_name']})"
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
                        INSERT INTO votes (competition_id, voter_user_id, participant_id, is_valid, invalid_reason, voted_at, updated_at)
                        VALUES (?, ?, ?, 1, NULL, ?, ?)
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
                    "msg": f"تم اعتماد صوتك بنجاح لصالح المتسابق {part['display_name']} (#{part_code})!",
                    "participant": updated_part,
                    "affected_part_ids": list(affected_part_ids),
                    "changed": existing_vote is not None,
                }

    async def revoke_vote_due_to_channel_leave(
        self,
        competition_id: int,
        voter_user_id: int,
    ) -> Optional[dict[str, Any]]:
        ts = now_ts()
        async with self._lock:
            assert self._conn is not None
            with self._conn:
                comp = self._conn.execute(
                    "SELECT * FROM competitions WHERE id = ? AND status = 'active'",
                    (competition_id,),
                ).fetchone()
                if not comp:
                    return None

                vote = self._conn.execute(
                    """
                    SELECT * FROM votes
                    WHERE competition_id = ? AND voter_user_id = ? AND is_valid = 1
                    """,
                    (competition_id, voter_user_id),
                ).fetchone()
                if not vote:
                    return None

                pid = int(vote["participant_id"])
                part = self._conn.execute(
                    "SELECT * FROM competition_participants WHERE id = ?",
                    (pid,),
                ).fetchone()
                if not part:
                    return None

                self._conn.execute(
                    """
                    UPDATE votes
                    SET is_valid = 0, invalid_reason = 'left_channel', updated_at = ?
                    WHERE id = ? AND is_valid = 1
                    """,
                    (ts, int(vote["id"])),
                )

                cnt_row = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM votes
                    WHERE competition_id = ? AND participant_id = ? AND is_valid = 1
                    """,
                    (competition_id, pid),
                ).fetchone()
                new_votes = int(cnt_row["cnt"]) if cnt_row else 0

                self._conn.execute(
                    "UPDATE competition_participants SET votes_count = ? WHERE id = ?",
                    (new_votes, pid),
                )
                self._conn.execute(
                    """
                    INSERT INTO vote_logs (competition_id, voter_user_id, participant_id, action, details, actor_user_id, created_at)
                    VALUES (?, ?, ?, 'revoked_left_channel', 'خصم الصوت تلقائياً بسبب مغادرة قناة المسابقة', ?, ?)
                    """,
                    (competition_id, voter_user_id, pid, voter_user_id, ts),
                )

                voter_row = self._conn.execute(
                    "SELECT user_id, username, first_name, last_name FROM users WHERE user_id = ?",
                    (voter_user_id,),
                ).fetchone()

                return {
                    "competition_id": competition_id,
                    "competition_title": comp["title"],
                    "participant_id": pid,
                    "participant_user_id": int(part["user_id"]),
                    "participant_name": part["display_name"],
                    "participant_code": get_participant_code(part),
                    "new_votes": new_votes,
                    "voter_user_id": voter_user_id,
                    "voter_row": dict(voter_row) if voter_row else None,
                }

    async def admin_delete_vote(self, vote_id: int, actor_id: int) -> tuple[bool, str, Optional[int], Optional[int]]:
        ts = now_ts()
        async with self._lock:
            assert self._conn is not None
            with self._conn:
                vote = self._conn.execute("SELECT * FROM votes WHERE id = ?", (vote_id,)).fetchone()
                if not vote:
                    return False, "الصوت غير موجود.", None, None
                comp_id = int(vote["competition_id"])
                pid = int(vote["participant_id"])
                voter_id = int(vote["voter_user_id"])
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

    async def delete_competition_completely(self, competition_id: int, actor_id: int) -> tuple[bool, str]:
        async with self._lock:
            assert self._conn is not None
            with self._conn:
                comp = self._conn.execute("SELECT id, title FROM competitions WHERE id = ?", (competition_id,)).fetchone()
                if not comp:
                    return False, "المسابقة غير موجودة أو تم حذفها."
                title = comp["title"]
                self._conn.execute("DELETE FROM scheduled_tasks WHERE task_type = 'end_competition' AND ref_id = ?", (competition_id,))
                self._conn.execute("DELETE FROM votes WHERE competition_id = ?", (competition_id,))
                self._conn.execute("DELETE FROM competition_participants WHERE competition_id = ?", (competition_id,))
                self._conn.execute("DELETE FROM competitions WHERE id = ?", (competition_id,))
                self._conn.execute(
                    """
                    INSERT INTO admin_logs (actor_id, action, target_type, target_id, details, created_at)
                    VALUES (?, 'delete_competition', 'competition', ?, ?, ?)
                    """,
                    (actor_id, str(competition_id), f"حذف المسابقة بعد الانتهاء/الإعلان: {title}", now_ts()),
                )
                return True, "تم حذف المسابقة من البوت بنجاح."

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
# خدمة التحقق من الاشتراك الإجباري وشروط انضمام الروليت وحماية المعدل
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


def is_member_status_active(member: Any) -> bool:
    valid_statuses = {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.CREATOR,
    }
    if member.status in valid_statuses:
        return True
    if hasattr(ChatMemberStatus, "RESTRICTED") and member.status == ChatMemberStatus.RESTRICTED:
        return bool(getattr(member, "is_member", False))
    return False


async def is_user_in_chat(bot: Bot, chat_target: int | str, user_id: int) -> Optional[bool]:
    try:
        member = await bot.get_chat_member(chat_target, user_id)
        return is_member_status_active(member)
    except TelegramBadRequest as exc:
        msg = exc.message.lower()
        if "user not found" in msg or "participant_id_invalid" in msg or "member not found" in msg:
            return False
        logger.warning("Chat membership check bad request chat=%s user=%s: %s", chat_target, user_id, exc.message)
        return None
    except Exception as exc:
        logger.warning("Chat membership check failed chat=%s user=%s: %s", chat_target, user_id, exc)
        return None


async def verify_bot_is_admin_in_channel(
    bot: Bot, chat_ref: str
) -> tuple[bool, str, Optional[str], str, Optional[int]]:
    target = channel_target_from_ref(chat_ref)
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
                int(chat.id),
            )
        invite_link = chat.invite_link
        if not invite_link and chat.username:
            invite_link = f"https://t.me/{chat.username}"
        return True, "تم التحقق من صلاحيات البوت بنجاح.", invite_link, chat_title, int(chat.id)
    except TelegramForbiddenError:
        return False, "لا يملك البوت وصولاً إلى القناة/المجموعة. أضف البوت كمشرف أولاً.", None, str(chat_ref), None
    except TelegramBadRequest as exc:
        return False, f"تعذر الوصول ({exc.message}). تأكد من المعرف أو إضافة البوت كمشرف.", None, str(chat_ref), None
    except Exception as exc:
        logger.exception("Error checking bot admin in channel %s: %s", chat_ref, exc)
        return False, "حدث خطأ تقني أثناء التحقق من صلاحيات البوت.", None, str(chat_ref), None


async def resolve_competition_chat_info(bot: Bot, comp: sqlite3.Row) -> tuple[int | str, str, Optional[str]]:
    pub_chat_id = comp["pub_chat_id"]
    target: int | str = int(pub_chat_id) if pub_chat_id else channel_target_from_ref(comp["pub_channel"])
    title = str(comp["pub_channel"])
    url = build_channel_url(comp["pub_channel"], None)
    try:
        chat = await bot.get_chat(target)
        title = chat.title or title
        if not pub_chat_id:
            await db.execute_write(
                "UPDATE competitions SET pub_chat_id = ? WHERE id = ?",
                (int(chat.id), int(comp["id"])),
            )
        target = int(chat.id)
        url = chat.invite_link or (f"https://t.me/{chat.username}" if chat.username else url)
    except Exception:
        pass
    return target, title, url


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
                chat_obj = await bot.get_chat(channel_target_from_ref(r["chat_id"]))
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
                chat_obj = await bot.get_chat(channel_target_from_ref(r["chat_id"]))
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
    for item in targets:
        chat_target = channel_target_from_ref(item["chat_id"])
        is_member = await is_user_in_chat(bot, chat_target, user_id)
        if not is_member:
            missing.append(item)

    return len(missing) == 0, missing


async def check_roulette_join_requirements(
    bot: Bot, roul: sqlite3.Row | dict[str, Any], user_id: int
) -> tuple[bool, list[dict[str, str]]]:
    missing: list[dict[str, str]] = []

    req_ch = (roul["require_channel"] or "").strip() if roul["require_channel"] else ""
    if req_ch:
        ch_target = channel_target_from_ref(req_ch)
        in_ch = await is_user_in_chat(bot, ch_target, user_id)
        if in_ch is not True:
            ch_url = build_channel_url(req_ch, roul["require_channel_url"])
            missing.append(
                {
                    "kind": "قناة",
                    "label": req_ch,
                    "url": ch_url or "",
                }
            )

    req_gr = (roul["require_group"] or "").strip() if roul["require_group"] else ""
    if req_gr:
        gr_target = channel_target_from_ref(req_gr)
        in_gr = await is_user_in_chat(bot, gr_target, user_id)
        if in_gr is not True:
            gr_url = build_channel_url(req_gr, roul["require_group_url"])
            missing.append(
                {
                    "kind": "مجموعة",
                    "label": req_gr,
                    "url": gr_url or "",
                }
            )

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
        colored_btn("🔵 المسابقات النشطة", style="primary", callback_data="adm:list_comps"),
        colored_btn("🔵 الروليت النشطة", style="primary", callback_data="adm:list_rouls"),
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
    contestant_code: str,
    votes_count: int = 0,
) -> InlineKeyboardMarkup:
    deep_url = f"https://t.me/{bot_username}?start=vote_{competition_id}_{contestant_code}"
    copy_url = f"https://t.me/{bot_username}?start=code_{competition_id}_{contestant_code}"
    b = InlineKeyboardBuilder()
    b.row(colored_btn(f"🤍 {votes_count}", style="primary", url=deep_url))
    b.row(
        colored_btn(
            "📋 نسخ كود المتسابق",
            style="success",
            copy_text=contestant_code,
            url=copy_url,
        )
    )
    return b.as_markup()


def format_contestant_post_text(
    comp_title: str,
    display_name: str,
    user_id: int,
    username: Optional[str],
    contestant_code: str,
    votes_count: int,
    is_disqualified: bool = False,
) -> str:
    base = (
        f"<b>المتسابق : {clickable_user_link(user_id, display_name)}</b>\n"
        f"<b>الكود : <code>{e(contestant_code)}</code></b>"
    )
    if is_disqualified:
        return base + "\n\n🚫 <b>تم استبعاد هذا المتسابق من المسابقة.</b>"
    return base


def format_participants_counter_text(current_count: int, max_participants: Optional[int]) -> str:
    max_txt = str(max_participants) if max_participants is not None else "∞"
    return f"👥 <b>المشاركين: {current_count}/{max_txt}</b>"


async def resolve_vote_condition_deep_link(bot: Bot, vote_code: str) -> Optional[str]:
    part = await db.find_participant_by_code(vote_code)
    if not part:
        return None

    comp = await db.fetch_one(
        "SELECT pub_channel, pub_chat_id FROM competitions WHERE id = ?",
        (int(part["competition_id"]),),
    )
    post_msg_id = part["post_msg_id"] if "post_msg_id" in part.keys() else None
    if comp and post_msg_id:
        pub_ch = str(comp["pub_channel"]).strip()
        if pub_ch.startswith("@"):
            slug = pub_ch[1:].strip()
            return f"https://t.me/{slug}/{int(post_msg_id)}"
        if pub_ch.startswith("https://t.me/"):
            slug = pub_ch.replace("https://t.me/", "", 1).split("/")[0].split("?")[0].strip()
            if slug and not slug.startswith("+"):
                return f"https://t.me/{slug}/{int(post_msg_id)}"
        chat_num = str(comp["pub_chat_id"] or pub_ch).strip()
        if chat_num.startswith("-100"):
            internal_id = chat_num[4:]
            if internal_id.isdigit():
                return f"https://t.me/c/{internal_id}/{int(post_msg_id)}"

    try:
        me = await bot.get_me()
        if me.username and part["comp_status"] == "active":
            p_code = get_participant_code(part)
            return f"https://t.me/{me.username}?start=vote_{int(part['competition_id'])}_{p_code}"
    except Exception:
        pass
    return None


def build_roulette_channel_post_text(
    roul: sqlite3.Row | dict[str, Any],
    participants_count: int,
    channel_title: Optional[str] = None,
    vote_url: Optional[str] = None,
) -> str:
    max_p = roul["max_participants"]
    counter_line = format_participants_counter_text(
        participants_count, int(max_p) if max_p is not None else None
    )

    cond_items: list[str] = []

    req_ch = (roul["require_channel"] or "").strip() if roul["require_channel"] else ""
    if req_ch:
        ch_url = build_channel_url(req_ch, roul["require_channel_url"])
        if ch_url:
            cond_items.append(f'• الشرط : انضم للقناة <a href="{html.escape(ch_url, quote=True)}">{e(req_ch)}</a>')
        else:
            cond_items.append(f"• الشرط : انضم للقناة {e(req_ch)}")

    req_gr = (roul["require_group"] or "").strip() if roul["require_group"] else ""
    if req_gr:
        gr_url = build_channel_url(req_gr, roul["require_group_url"])
        if gr_url:
            cond_items.append(f'• الشرط : انضم للمجموعة <a href="{html.escape(gr_url, quote=True)}">{e(req_gr)}</a>')
        else:
            cond_items.append(f"• الشرط : انضم للمجموعة {e(req_gr)}")

    req_code = (roul["require_vote_code"] or "").strip() if roul["require_vote_code"] else ""
    if req_code:
        if vote_url:
            cond_items.append(f'• الشرط : التصويت <a href="{html.escape(vote_url, quote=True)}">هنــــــــــــــــــــا</a>')
        else:
            cond_items.append("• الشرط : التصويت هنــــــــــــــــــــا")

    if not cond_items:
        cond_items.append("• الشرط : بدون شروط")

    cond_quote = "<blockquote>" + "\n".join(cond_items) + "</blockquote>"
    info_quote = f"<blockquote>{counter_line}\n• {e(roul['title'])}</blockquote>"

    return (
        f"• مرحبا بكم | <b>{e(roul['title'])}</b> 👑\n"
        f"{cond_quote}\n"
        f"{info_quote}"
    )


def build_roulette_join_keyboard(
    bot_username: str,
    roulette_id: int,
    vote_url: Optional[str] = None,
    vote_code: Optional[str] = None,
) -> InlineKeyboardMarkup:
    join_url = f"https://t.me/{bot_username}?start=joinroul_{roulette_id}"
    kb = InlineKeyboardBuilder()
    kb.row(colored_btn("🔸 اضغط لـ المشاركة 🔸", style="primary", url=join_url))
    kb.row(colored_btn("🔹 تدوير الروليت 🔹", style="danger", callback_data=f"rpub:spin:{roulette_id}"))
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

    ch_title = await resolve_channel_display_name(bot, roul["pub_channel"])
    req_code = (roul["require_vote_code"] or "").strip() if roul["require_vote_code"] else ""
    vote_url = await resolve_vote_condition_deep_link(bot, req_code) if req_code else None

    new_text = build_roulette_channel_post_text(
        roul=roul,
        participants_count=participants_count,
        channel_title=ch_title,
        vote_url=vote_url,
    )
    kb = build_roulette_join_keyboard(
        bot_username=bot_uname,
        roulette_id=roulette_id,
        vote_url=vote_url,
        vote_code=req_code or None,
    )
    target_chat = channel_target_from_ref(roul["pub_channel"])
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


async def refresh_competition_announcement_post(bot: Bot, competition_id: int) -> None:
    comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (competition_id,))
    if not comp or not comp["announcement_msg_id"]:
        return

    try:
        me = await bot.get_me()
        bot_uname = me.username or ""
    except Exception:
        bot_uname = ""

    join_url = f"https://t.me/{bot_uname}?start=joincomp_{competition_id}"
    kb = InlineKeyboardBuilder()
    if comp["status"] == "active":
        kb.row(colored_btn("🟢 انضم إلى المسابقة", style="success", url=join_url))

    wmode_label = "تلقائي من البوت" if (comp["winner_announce_mode"] or "auto") == "auto" else "يدوي من صاحب المسابقة"
    post_caption = (
        f"🏆 <b>{e(comp['title'])}</b>\n\n"
        f"{e(comp['description'])}\n\n"
        f"🏅 عدد الفائزين: <b>{comp['winners_count']}</b>\n"
        f"📣 إعلان الفائز: <b>{wmode_label}</b>\n"
        f"⏳ المدة: <b>{format_duration_ar(int(comp['duration_seconds']))}</b>"
    )
    target_chat = channel_target_from_ref(comp["pub_channel"])
    msg_id = int(comp["announcement_msg_id"])
    markup = kb.as_markup() if comp["status"] == "active" else None

    try:
        if comp["media_type"] in ("photo", "video") and comp["media_file_id"]:
            await bot.edit_message_caption(
                chat_id=target_chat,
                message_id=msg_id,
                caption=post_caption,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
            )
        else:
            await bot.edit_message_text(
                chat_id=target_chat,
                message_id=msg_id,
                text=post_caption,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
            )
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message.lower():
            logger.warning("Could not refresh competition announcement %s: %s", competition_id, exc.message)
    except Exception as exc:
        logger.warning("Error refreshing competition announcement %s: %s", competition_id, exc)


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

        is_disq = bool(part["is_disqualified"])
        if is_disq:
            real_votes = 0
        else:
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
        p_code = get_participant_code(part)
        text = format_contestant_post_text(
            comp_title=comp["title"],
            display_name=part["display_name"],
            user_id=int(part["user_id"]),
            username=part["username"],
            contestant_code=p_code,
            votes_count=real_votes,
            is_disqualified=is_disq,
        )
        kb = (
            None
            if is_disq
            else build_contestant_post_keyboard(
                bot_username=me.username or "",
                competition_id=competition_id,
                contestant_code=p_code,
                votes_count=real_votes,
            )
        )
        target_chat = channel_target_from_ref(comp["pub_channel"])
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
# معالجة مغادرة قناة المسابقة وخصم الصوت وإشعار المتسابق
# ==============================================================================
async def handle_voter_left_competition_channel(
    bot: Bot,
    competition_id: int,
    voter_user_id: int,
    tg_user: Optional[Any] = None,
) -> None:
    if tg_user is not None:
        await db.upsert_user(
            tg_user.id,
            getattr(tg_user, "username", None),
            getattr(tg_user, "first_name", None),
            getattr(tg_user, "last_name", None),
        )

    revoked = await db.revoke_vote_due_to_channel_leave(competition_id, voter_user_id)
    if not revoked:
        return

    if post_batcher:
        post_batcher.schedule_update(competition_id, int(revoked["participant_id"]))

    voter_db = revoked.get("voter_row") or {}
    if tg_user is not None:
        leaver_name = getattr(tg_user, "full_name", None) or getattr(tg_user, "first_name", None) or f"مستخدم {voter_user_id}"
        leaver_username = getattr(tg_user, "username", None) or voter_db.get("username")
    else:
        full_db = f"{voter_db.get('first_name') or ''} {voter_db.get('last_name') or ''}".strip()
        leaver_name = full_db or f"مستخدم {voter_user_id}"
        leaver_username = voter_db.get("username")

    leaver_uname_txt = f"@{str(leaver_username).lstrip('@')}" if leaver_username else "غير متوفر"

    notify_text = (
        "⚠️ <b>تنبيه خصم صوت في المسابقة</b>\n\n"
        f"تم خصم <b>صوت واحد</b> من رصيدك في مسابقة <b>{e(revoked['competition_title'])}</b> "
        f"(كودك: <code>{e(revoked['participant_code'])}</code>) بسبب مغادرة الشخص الذي صوّت لك قناة المسابقة.\n\n"
        "📋 <b>بيانات الحساب الذي غادر القناة:</b>\n"
        f"👤 <b>الاسم:</b> {clickable_user_link(voter_user_id, leaver_name)}\n"
        f"🔗 <b>اليوزر:</b> {e(leaver_uname_txt)}\n"
        f"🆔 <b>الأيدي:</b> <code>{voter_user_id}</code>\n\n"
        f"❤️ <b>رصيد أصواتك الحالي:</b> <b>{revoked['new_votes']}</b>"
    )
    await safe_send_user_text(bot, int(revoked["participant_user_id"]), notify_text)


# ==============================================================================
# منطق إنهاء المسابقات والسحب اليدوي للروليت وإعلان النتائج والحذف التلقائي
# ==============================================================================
async def safe_send_channel_text(
    bot: Bot,
    pub_channel: str,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> Optional[int]:
    target = channel_target_from_ref(pub_channel)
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
    target = channel_target_from_ref(pub_channel)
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
    p_code = get_participant_code(winner)
    return (
        f"{prefix}<b>{clickable_user_link(uid, winner['display_name'])}</b>{user_line}\n"
        f"🔢 الكود: <code>{e(p_code)}</code> | "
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
        return True, "تم إنهاء المسابقة وحذفها من البوت مسبقاً."

    if post_batcher:
        await post_batcher.flush_all()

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
                names_tied = "، ".join(f"{x['display_name']} (#{get_participant_code(x)})" for x in grp)
                names_won = "، ".join(f"{x['display_name']} (#{get_participant_code(x)})" for x in picked)
                tie_break_notes.append(
                    f"تعادل برصيد {grp[0]['votes_count']} صوت بين ({names_tied}) وتم اختيار ({names_won}) بسحب عشوائي موثق."
                )

    summary_plain = " | ".join(
        f"{idx + 1}. {w['display_name']} [{w['user_id']}] ({w['votes_count']} صوت)"
        for idx, w in enumerate(selected_winners)
    ) or "لا يوجد فائزون"

    announce_mode = comp["winner_announce_mode"] or "auto"
    total_votes_row = await db.fetch_one(
        "SELECT COUNT(*) AS cnt FROM votes WHERE competition_id = ? AND is_valid = 1",
        (competition_id,),
    )
    total_votes = int(total_votes_row["cnt"]) if total_votes_row else 0

    creator_id = int(comp["created_by"])

    if announce_mode == "auto":
        await publish_competition_winners_to_channel(bot, comp, selected_winners)
        report_lines = [
            "📋 <b>تقرير انتهاء المسابقة لصاحب المسابقة</b>",
            f"• المسابقة: <b>{e(comp['title'])}</b>",
            f"• عدد المشاركين المؤهلين: <b>{len(parts)}</b>",
            f"• إجمالي الأصوات المحتسبة: <b>{total_votes}</b>",
            f"• الفائزون: <b>{e(summary_plain)}</b>",
            "• تم إعلان الفائزين في القناة وحذف المسابقة تلقائياً من البوت.",
        ]
        if tie_break_notes:
            report_lines.append("• <b>كسر التعادل:</b> " + e(" / ".join(tie_break_notes)))

        report_text = "\n".join(report_lines)
        await safe_send_user_text(bot, creator_id, report_text)
        if OWNER_ID != creator_id:
            await safe_send_user_text(bot, OWNER_ID, report_text)

        await db.delete_competition_completely(competition_id, actor_id or creator_id)
        return True, "تم إعلان الفائزين وحذف المسابقة تلقائياً من البوت."

    await db.execute_write(
        "UPDATE competitions SET winners_summary = ?, updated_at = ? WHERE id = ?",
        (summary_plain, now_ts(), competition_id),
    )
    report_lines = [
        "📋 <b>تقرير انتهاء وقت المسابقة (إعلان يدوي)</b>",
        f"• المسابقة: <b>{e(comp['title'])}</b>",
        f"• عدد المشاركين المؤهلين: <b>{len(parts)}</b>",
        f"• إجمالي الأصوات المحتسبة: <b>{total_votes}</b>",
        f"• المتصدرون حسب الأصوات: <b>{e(summary_plain)}</b>",
        "• اختر وإعلن الفائز من قسم <b>«مسابقاتي وروليتاتي»</b>، وسيتم حذف المسابقة من البوت فور إعلان الفائز.",
    ]
    if tie_break_notes:
        report_lines.append("• <b>كسر التعادل:</b> " + e(" / ".join(tie_break_notes)))

    report_text = "\n".join(report_lines)
    await safe_send_user_text(bot, creator_id, report_text)
    if OWNER_ID != creator_id:
        await safe_send_user_text(bot, OWNER_ID, report_text)

    await db.log_admin(
        actor_id or creator_id,
        "finalize_competition_manual",
        "competition",
        str(competition_id),
        f"إرسال تقرير الإعلان اليدوي: {summary_plain}",
    )
    return True, "تم إرسال التقرير؛ اختر الفائز من «مسابقاتي وروليتاتي» لإعلانه وحذف المسابقة."


async def announce_specific_competition_winner(
    bot: Bot,
    competition_id: int,
    participant_id: int,
    actor_id: int,
) -> tuple[bool, str]:
    comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (competition_id,))
    if not comp:
        return False, "المسابقة غير موجودة أو تم حذفها."
    if not await db.can_announce_comp_winner(actor_id, comp):
        return False, "إعلان الفائز مخصص لصاحب المسابقة أو مالك البوت فقط."

    part = await db.fetch_one(
        "SELECT * FROM competition_participants WHERE id = ? AND competition_id = ?",
        (participant_id, competition_id),
    )
    if not part:
        return False, "تعذر العثور على المتسابق."

    p_code = get_participant_code(part)
    uname_display = f"@{str(part['username']).lstrip('@')}" if part["username"] else None
    uname_line = f"🔗 <b>اليوزر:</b> {e(uname_display)}\n" if uname_display else ""
    msg_txt = (
        f"🏆 <b>إعلان الفائز في مسابقة: {e(comp['title'])}</b>\n\n"
        f"🥇 <b>الفائز:</b> <b>{clickable_user_link(int(part['user_id']), part['display_name'])}</b>\n"
        f"{uname_line}"
        f"🔢 <b>كود المشارك:</b> <code>{e(p_code)}</code>\n"
        f"❤️ <b>الأصوات المسجلة:</b> <b>{part['votes_count']}</b>\n\n"
        "🎉 <b>ألف مبروك للفائز!</b>"
    )
    await safe_send_channel_text(bot, comp["pub_channel"], msg_txt)
    await db.delete_competition_completely(competition_id, actor_id)
    return True, "تم نشر إعلان الفائز في القناة وحذف المسابقة من البوت."


def format_roulette_announcement_html(
    roul: sqlite3.Row | dict[str, Any],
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

    footer = f"• {e(roul['title'])}"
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
        roul_row = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (roulette_id,))
        roul: Optional[sqlite3.Row | dict[str, Any]] = roul_row or fallback_roul
        if not roul:
            return False, "الروليت غير موجودة أو تم حذفها بعد تدويرها."

        ts = now_ts()
        if roul_row:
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
                f"🎡 <b>تم تدوير الروليت: {e(roul['title'])}</b>\n\n"
                "ℹ️ لا يوجد مشاركون مسجلون في الروليت حالياً."
            )
            await safe_send_channel_text(bot, roul["pub_channel"], msg_empty)
            if not is_reroll and roul_row:
                await db.delete_roulette_completely(roulette_id, actor_id or int(roul["created_by"]))
            return True, "تم تدوير الروليت وحذفها من البوت."

        winners_count = max(1, int(roul["winners_count"] or 1))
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

        for rank_idx, w in enumerate(picked_winners, start=1):
            await db.execute_write(
                """
                INSERT INTO roulette_winners (
                    roulette_id, user_id, display_name, username, rank_order,
                    draw_method, round_number, reason, won_at
                ) VALUES (?, ?, ?, ?, ?, 'manual', ?, ?, ?)
                """,
                (
                    roulette_id,
                    int(w["user_id"]),
                    w["display_name"],
                    w.get("username"),
                    rank_idx,
                    2 if is_reroll else 1,
                    reroll_reason,
                    ts,
                ),
            )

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
        creator_id = int(roul["created_by"] or OWNER_ID)
        report_txt = f"🎡 <b>تقرير تدوير الروليت</b>\n• العنوان: <b>{e(roul['title'])}</b>\n• الفائزون: <b>{e(winners_names)}</b>"
        await safe_send_user_text(bot, creator_id, report_txt)
        if OWNER_ID != creator_id:
            await safe_send_user_text(bot, OWNER_ID, report_txt)

        if not is_reroll and roul_row:
            await db.delete_roulette_completely(roulette_id, actor_id or creator_id)
            return True, "تم إعلان الفائز وحذف الروليت من البوت."

        return True, "تم اختيار فائز آخر ونشر النتيجة بنجاح."
    except Exception as exc:
        logger.exception("Error in run_roulette_draw for roulette %s: %s", roulette_id, exc)
        return False, f"حدث خطأ أثناء إعلان الفائز: {exc}"


# ==============================================================================
# نظام المهام التلقائية للمسابقات وفحص مغادرة قناة المسابقة في الخلفية
# ==============================================================================
class TaskScheduler:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._task: Optional[asyncio.Task[None]] = None
        self._running = False
        self._last_sub_audit: float = 0.0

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
        await db.execute_write("DELETE FROM competitions WHERE status = 'ended'")
        await db.execute_write("DELETE FROM scheduled_tasks WHERE task_type = 'end_roulette'")

        active_comps = await db.fetch_all("SELECT id, ends_at FROM competitions WHERE status = 'active'")
        for c in active_comps:
            ends_at = int(c["ends_at"] or (ts + 60))
            await db.upsert_scheduled_task("end_competition", int(c["id"]), ends_at)

        await db.execute_write(
            "UPDATE scheduled_tasks SET status = 'pending', updated_at = ? WHERE status = 'running'",
            (ts,),
        )

    async def _audit_active_voters_membership(self) -> None:
        active_comps = await db.fetch_all(
            "SELECT id, pub_channel, pub_chat_id FROM competitions WHERE status = 'active'"
        )
        for comp in active_comps:
            cid = int(comp["id"])
            chat_target, _, _ = await resolve_competition_chat_info(self.bot, comp)
            voters = await db.fetch_all(
                "SELECT voter_user_id FROM votes WHERE competition_id = ? AND is_valid = 1",
                (cid,),
            )
            for v in voters:
                v_uid = int(v["voter_user_id"])
                still_member = await is_user_in_chat(self.bot, chat_target, v_uid)
                if still_member is False:
                    await handle_voter_left_competition_channel(self.bot, cid, v_uid)
                await asyncio.sleep(0.05)

    async def _loop(self) -> None:
        while self._running:
            try:
                await self._tick()
                now_m = time.monotonic()
                if now_m - self._last_sub_audit >= SUB_AUDIT_INTERVAL:
                    self._last_sub_audit = now_m
                    await self._audit_active_voters_membership()
                await asyncio.sleep(2.0)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("TaskScheduler tick error: %s", exc)
                await asyncio.sleep(4.0)

    async def _tick(self) -> None:
        ts = now_ts()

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
                    if not comp:
                        ok, info = True, "تم حذف المسابقة مسبقاً"
                    elif comp["status"] == "paused":
                        await db.execute_write(
                            "UPDATE scheduled_tasks SET status = 'pending', run_at = ?, updated_at = ? WHERE id = ?",
                            (ts + 3600, ts, tid),
                        )
                        continue
                    else:
                        ok, info = await finalize_competition(self.bot, ref_id)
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
    extra_id: Optional[str] = None,
) -> bool:
    if user_id == OWNER_ID:
        return True
    is_sub, missing = await check_user_subscriptions(bot, user_id)
    if is_sub:
        return True
    check_cb = f"chksub:{purpose}:{target_id or 0}:{extra_id or '0'}"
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


async def enforce_competition_channel_membership(
    bot: Bot,
    user_id: int,
    chat_id: int,
    comp: sqlite3.Row,
    purpose: str,
    extra_id: Optional[str] = None,
) -> bool:
    target_chat, ch_title, ch_url = await resolve_competition_chat_info(bot, comp)
    is_mem = await is_user_in_chat(bot, target_chat, user_id)
    if is_mem is True:
        return True

    check_cb = f"chksub:{purpose}:{int(comp['id'])}:{extra_id or '0'}"
    b = InlineKeyboardBuilder()
    if ch_url:
        b.row(colored_btn(f"🔵 اشترك في قناة المسابقة: {ch_title}", style="primary", url=ch_url))
    else:
        b.row(colored_btn(f"🔵 قناة المسابقة: {ch_title}", style="primary", callback_data="noop"))
    b.row(colored_btn("🟢 تحققت من الاشتراك، متابعة", style="success", callback_data=check_cb))

    await bot.send_message(
        chat_id=chat_id,
        text=(
            "📢 <b>يجب الاشتراك في قناة المسابقة أولاً!</b>\n\n"
            f"للتصويت أو المشاركة في مسابقة <b>{e(comp['title'])}</b>، اشترك في قناة المسابقة أولاً "
            "وابْقَ مشتركاً فيها حتى لا يُخصم صوتك تلقائياً:"
        ),
        reply_markup=b.as_markup(),
        parse_mode=ParseMode.HTML,
    )
    return False


async def start_verification_flow(
    bot: Bot,
    user_id: int,
    chat_id: int,
    purpose: str,
    target_id: Optional[int] = None,
    extra_id: Optional[str] = None,
) -> None:
    if not await enforce_force_sub_prompt(bot, user_id, chat_id, purpose, target_id, extra_id):
        return

    if purpose in ("vote_comp", "join_comp") and target_id:
        comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (target_id,))
        if comp:
            if purpose == "vote_comp" and extra_id:
                part = await db.fetch_one(
                    "SELECT user_id FROM competition_participants WHERE competition_id = ? AND contestant_code = ? AND is_disqualified = 0",
                    (target_id, str(extra_id)),
                )
                if not part and str(extra_id).isdigit():
                    part = await db.fetch_one(
                        "SELECT user_id FROM competition_participants WHERE competition_id = ? AND contestant_number = ? AND is_disqualified = 0",
                        (target_id, int(extra_id)),
                    )
                if part and int(part["user_id"]) == int(user_id):
                    await bot.send_message(
                        chat_id=chat_id,
                        text="⛔ <b>لا يمكنك التصويت لنفسك في المسابقة!</b>",
                        parse_mode=ParseMode.HTML,
                    )
                    return

            if not await enforce_competition_channel_membership(bot, user_id, chat_id, comp, purpose, extra_id):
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
    extra_id: Optional[str],
) -> None:
    if not await enforce_force_sub_prompt(bot, user_id, chat_id, purpose, target_id, extra_id):
        return

    if purpose == "join_comp" and target_id:
        await process_join_competition(bot, user_id, chat_id, display_name, username, target_id)
    elif purpose == "vote_comp" and target_id and extra_id:
        await process_cast_vote(bot, user_id, chat_id, target_id, str(extra_id))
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

    if not await enforce_competition_channel_membership(bot, user_id, chat_id, comp, "join_comp", None):
        return

    status, part_row = await db.register_competition_participant(
        competition_id, user_id, display_name, username
    )
    if status == "already_joined" and part_row:
        existing_code = get_participant_code(part_row)
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"ℹ️ أنت مسجل مسبقاً في مسابقة <b>{e(comp['title'])}</b>\n"
                f"🔢 كود مشاركتك: <code>{e(existing_code)}</code>"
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

    contestant_code = get_participant_code(part_row)
    me = await bot.get_me()
    post_text = format_contestant_post_text(
        comp_title=comp["title"],
        display_name=display_name,
        user_id=user_id,
        username=username,
        contestant_code=contestant_code,
        votes_count=0,
    )
    post_kb = build_contestant_post_keyboard(
        bot_username=me.username or "",
        competition_id=competition_id,
        contestant_code=contestant_code,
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
            f"🔢 كود المشارك: <code>{e(contestant_code)}</code>\n"
            f"📢 تم نشر بطاقة مشاركتك في قناة المسابقة."
        ),
        parse_mode=ParseMode.HTML,
    )


async def process_cast_vote(
    bot: Bot,
    user_id: int,
    chat_id: int,
    competition_id: int,
    contestant_key: str,
) -> None:
    comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (competition_id,))
    if not comp or comp["status"] != "active":
        await bot.send_message(chat_id=chat_id, text="⚠️ المسابقة غير متاحة للتصويت حالياً.")
        return

    if not await enforce_force_sub_prompt(bot, user_id, chat_id, "vote_comp", competition_id, contestant_key):
        return

    part = await db.fetch_one(
        """
        SELECT * FROM competition_participants
        WHERE competition_id = ? AND contestant_code = ? AND is_disqualified = 0
        """,
        (competition_id, contestant_key),
    )
    if not part and contestant_key.isdigit():
        part = await db.fetch_one(
            """
            SELECT * FROM competition_participants
            WHERE competition_id = ? AND contestant_number = ? AND is_disqualified = 0
            """,
            (competition_id, int(contestant_key)),
        )

    if not part:
        await bot.send_message(chat_id=chat_id, text="⚠️ كود المتسابق غير صحيح أو تم استبعاده.")
        return

    if int(part["user_id"]) == int(user_id):
        await bot.send_message(
            chat_id=chat_id,
            text="⛔ <b>لا يمكنك التصويت لنفسك في المسابقة!</b>",
            parse_mode=ParseMode.HTML,
        )
        return

    if not await enforce_competition_channel_membership(bot, user_id, chat_id, comp, "vote_comp", contestant_key):
        return

    p_code = get_participant_code(part)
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
            f"🔢 الكود: <code>{e(p_code)}</code>\n\n"
            "⚠️ تنبيه: يُحتسب صوت واحد فقط، وإذا غادرت قناة المسابقة سيُخصم صوتك تلقائياً ويتم إبلاغ المتسابق."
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
        await bot.send_message(chat_id=chat_id, text="⚠️ هذا الروليت غير نشط حالياً أو تم تدويره.")
        return

    ok_joins, missing_joins = await check_roulette_join_requirements(bot, roul, user_id)
    if not ok_joins:
        b_join = InlineKeyboardBuilder()
        lines_req = [
            "📢 <b>شروط الانضمام المطلوبة لهذا الروليت</b>\n",
            "يجب الانضمام إلى الجهات التالية أولاً ثم الضغط على زر التحقق:",
        ]
        for m_item in missing_joins:
            lines_req.append(f"• {m_item['kind']}: <code>{e(m_item['label'])}</code>")
            if m_item.get("url"):
                b_join.row(colored_btn(f"🔵 انضمام إلى {m_item['kind']}: {m_item['label']}", style="primary", url=m_item["url"]))
        b_join.row(colored_btn("🟢 تحققت من الانضمام، أعد المشاركة", style="success", callback_data=f"rjoin:retry:{roulette_id}"))
        await bot.send_message(
            chat_id=chat_id,
            text="\n".join(lines_req),
            reply_markup=b_join.as_markup(),
            parse_mode=ParseMode.HTML,
        )
        return

    req_code = (roul["require_vote_code"] or "").strip() if roul["require_vote_code"] else ""
    if req_code:
        ok_vote, reason_txt, target_part = await db.check_vote_condition_satisfied(user_id, req_code)
        if not ok_vote:
            b = InlineKeyboardBuilder()
            if target_part:
                vote_url = await resolve_vote_condition_deep_link(bot, req_code)
                if vote_url:
                    b.row(colored_btn("🟢 التوجه للتصويت", style="success", url=vote_url))
            b.row(colored_btn("🔵 تحققت من التصويت، أعد المشاركة", style="primary", callback_data=f"rjoin:retry:{roulette_id}"))
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    "🗳️ <b>شرط التصويت في هذا الروليت</b>\n\n"
                    "يجب أولاً إتمام التصويت المطلوب قبل المشاركة في الروليت.\n"
                    f"• الحالة: {reason_txt}\n\n"
                    "بعد إتمام التصويت، اضغط على زر إعادة المشاركة:"
                ),
                reply_markup=b.as_markup(),
                parse_mode=ParseMode.HTML,
            )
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
                "سيتم إعلان الفائز عندما يقوم صاحب الروليت بتدوير الروليت."
            ),
            parse_mode=ParseMode.HTML,
        )
    else:
        await bot.send_message(chat_id=chat_id, text="⚠️ تعذر تسجيل مشاركتك في الروليت.")


# ==============================================================================
# الراوتر الرئيسي: مراقبة مغادرة قناة المسابقة، الأوامر، الروابط العميقة، القائمة
# ==============================================================================
router = Router()


@router.chat_member()
async def on_channel_member_updated(event: ChatMemberUpdated, bot: Bot) -> None:
    old_active = is_member_status_active(event.old_chat_member)
    new_active = is_member_status_active(event.new_chat_member)
    if not (old_active and not new_active):
        return

    leaver = event.new_chat_member.user
    if not leaver or leaver.is_bot:
        return

    chat_id = int(event.chat.id)
    chat_username = f"@{event.chat.username.lower()}" if event.chat.username else None

    active_comps = await db.fetch_all(
        "SELECT id, pub_channel, pub_chat_id FROM competitions WHERE status = 'active'"
    )
    for comp in active_comps:
        matched = False
        if comp["pub_chat_id"] is not None and int(comp["pub_chat_id"]) == chat_id:
            matched = True
        else:
            ref = str(comp["pub_channel"]).strip().lower()
            if ref.lstrip("-").isdigit() and int(ref) == chat_id:
                matched = True
            elif chat_username and ref == chat_username:
                matched = True
                await db.execute_write(
                    "UPDATE competitions SET pub_chat_id = ? WHERE id = ?",
                    (chat_id, int(comp["id"])),
                )

        if matched:
            await handle_voter_left_competition_channel(bot, int(comp["id"]), int(leaver.id), leaver)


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
        reason = ban_row["reason"] if ban_row["reason"] else "مخالفة القوانين"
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


@router.callback_query(F.data.startswith("rjoin:retry:"))
async def cb_roulette_retry_after_vote(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    rid_str = (cb.data or "").split(":")[-1]
    if not rid_str.isdigit():
        await cb.answer("معرف غير صالح.", show_alert=True)
        return
    rid = int(rid_str)
    await cb.answer()
    display_name = cb.from_user.full_name or cb.from_user.first_name or f"User {cb.from_user.id}"
    await process_join_roulette(bot, cb.from_user.id, cb.message.chat.id, display_name, cb.from_user.username, rid)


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
            p_extra = "0"
            if payload:
                parts = payload.split("_")
                if len(parts) == 2 and parts[0] == "joincomp" and parts[1].isdigit():
                    p_purpose, p_target = "join_comp", int(parts[1])
                elif len(parts) >= 3 and parts[0] == "vote" and parts[1].isdigit():
                    p_purpose, p_target, p_extra = "vote_comp", int(parts[1]), "_".join(parts[2:])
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

            if len(parts) >= 3 and parts[0] == "vote" and parts[1].isdigit():
                comp_id = int(parts[1])
                c_code = "_".join(parts[2:])
                comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (comp_id,))
                if not comp or comp["status"] != "active":
                    await msg.answer("⚠️ التصويت متوقف حالياً لأن المسابقة غير نشطة.", reply_markup=main_reply_keyboard(is_bot_owner))
                    return
                await start_verification_flow(bot, msg.from_user.id, msg.chat.id, "vote_comp", comp_id, c_code)
                return

            if len(parts) >= 3 and parts[0] == "code" and parts[1].isdigit():
                comp_id = int(parts[1])
                c_code = "_".join(parts[2:])
                part = await db.fetch_one(
                    "SELECT display_name, contestant_code, contestant_number FROM competition_participants WHERE competition_id = ? AND contestant_code = ?",
                    (comp_id, c_code),
                )
                if not part and c_code.isdigit():
                    part = await db.fetch_one(
                        "SELECT display_name, contestant_code, contestant_number FROM competition_participants WHERE competition_id = ? AND contestant_number = ?",
                        (comp_id, int(c_code)),
                    )
                code_str = get_participant_code(part) if part else c_code
                p_name = e(part["display_name"]) if part else ""
                await msg.answer(
                    f"📋 <b>كود المتسابق {p_name}:</b>\n<code>{e(code_str)}</code>",
                    reply_markup=main_reply_keyboard(is_bot_owner),
                    parse_mode=ParseMode.HTML,
                )
                return

            if len(parts) == 2 and parts[0] == "joinroul" and parts[1].isdigit():
                roul_id = int(parts[1])
                roul = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (roul_id,))
                if not roul or roul["status"] != "active":
                    await msg.answer("⚠️ هذا الروليت غير نشط حالياً أو تم تدويره.", reply_markup=main_reply_keyboard(is_bot_owner))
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


@router.callback_query(F.data.startswith("rpub:spin:"))
async def cb_public_roulette_spin(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user:
        return
    rid = int((cb.data or "").split(":")[-1])
    r = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    if not r:
        await cb.answer("هذه الروليت غير متاحة أو تم تدويرها مسبقاً.", show_alert=True)
        return
    if not await db.can_manage_roulette(cb.from_user.id, r):
        if cb.message and cb.message.chat:
            try:
                member = await bot.get_chat_member(cb.message.chat.id, cb.from_user.id)
                if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
                    await cb.answer("⛔ تدوير الروليت مخصص لصاحب الروليت أو مشرفي القناة.", show_alert=True)
                    return
            except Exception:
                await cb.answer("⛔ تدوير الروليت مخصص لصاحب الروليت أو الإدارة.", show_alert=True)
                return
        else:
            await cb.answer("⛔ تدوير الروليت مخصص لصاحب الروليت أو الإدارة.", show_alert=True)
            return

    ok, info = await run_roulette_draw(bot, rid, cb.from_user.id, is_reroll=False)
    await cb.answer(info, show_alert=True)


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
                if ln.startswith("• "):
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
        extra_id = str(sess["extra_id"]) if sess["extra_id"] is not None else None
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
    if len(parts) < 4:
        await cb.answer("طلب غير صالح.", show_alert=True)
        return

    purpose = parts[1]
    target_id = int(parts[2]) if parts[2].isdigit() and int(parts[2]) > 0 else None
    raw_extra = ":".join(parts[3:])
    extra_id = raw_extra if raw_extra and raw_extra != "0" else None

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

    if purpose in ("vote_comp", "join_comp") and target_id:
        comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (target_id,))
        if comp:
            target_chat, _, _ = await resolve_competition_chat_info(bot, comp)
            in_comp_ch = await is_user_in_chat(bot, target_chat, cb.from_user.id)
            if in_comp_ch is not True:
                await cb.answer("❌ يجب الاشتراك في قناة المسابقة نفسها أولاً!", show_alert=True)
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

    comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (comp_id,))
    part = await db.fetch_one(
        "SELECT * FROM competition_participants WHERE id = ? AND competition_id = ? AND is_disqualified = 0",
        (part_id, comp_id),
    )
    if not comp or comp["status"] != "active" or not part:
        await cb.answer("المسابقة مغلقة أو المتسابق غير متاح.", show_alert=True)
        return

    if int(part["user_id"]) == int(cb.from_user.id):
        await cb.answer("⛔ لا يمكنك التصويت لنفسك في المسابقة!", show_alert=True)
        try:
            await cb.message.edit_text("⛔ <b>لا يمكنك التصويت لنفسك في المسابقة!</b>", parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return

    target_chat, ch_title, ch_url = await resolve_competition_chat_info(bot, comp)
    in_comp_ch = await is_user_in_chat(bot, target_chat, cb.from_user.id)
    if in_comp_ch is not True:
        await cb.answer("⚠️ يجب أن تكون مشتركاً في قناة المسابقة أولاً!", show_alert=True)
        p_code = get_participant_code(part)
        check_cb = f"chksub:vote_comp:{comp_id}:{p_code}"
        b = InlineKeyboardBuilder()
        if ch_url:
            b.row(colored_btn(f"🔵 اشترك في قناة المسابقة: {ch_title}", style="primary", url=ch_url))
        b.row(colored_btn("🟢 تحققت من الاشتراك، أعد التصويت", style="success", callback_data=check_cb))
        try:
            await cb.message.edit_text(
                "📢 <b>عذراً، لست مشتركاً في قناة المسابقة!</b>\n\n"
                "اشترك في قناة المسابقة أولاً ثم اضغط على زر التحقق لإتمام التصويت:",
                reply_markup=b.as_markup(),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
        return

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
            f"🟢 <b>{e(res['msg'])}</b>\n\n"
            "📌 ملاحظة: بقاء صوتك محسوباً يتطلب بقاءك مشتركاً في قناة المسابقة.",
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
    for r in rouls:
        cnt_row = await db.fetch_one(
            "SELECT COUNT(*) AS cnt FROM roulette_participants WHERE roulette_id = ? AND is_excluded = 0",
            (int(r["id"]),),
        )
        p_cnt = int(cnt_row["cnt"]) if cnt_row else 0
        max_txt = str(r["max_participants"]) if r["max_participants"] is not None else "∞"
        extra_tags: list[str] = []
        if r["require_channel"]:
            extra_tags.append("شرط قناة")
        if r["require_group"]:
            extra_tags.append("شرط مجموعة")
        if r["require_vote_code"]:
            extra_tags.append("شرط تصويت")
        cond_txt = (" | " + " + ".join(extra_tags)) if extra_tags else ""
        lines.append(
            f"• <b>{e(r['title'])}</b> | الجائزة: <b>{e(r['prize_text'])}</b>{cond_txt} | المشاركون: <b>{p_cnt}/{max_txt}</b>"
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
        "SELECT * FROM competitions WHERE created_by = ? AND status IN ('active', 'paused') ORDER BY id DESC LIMIT 10",
        (uid,),
    )
    rouls = await db.fetch_all(
        "SELECT * FROM roulettes WHERE created_by = ? AND status IN ('active', 'paused') ORDER BY id DESC LIMIT 10",
        (uid,),
    )
    if not comps and not rouls:
        await msg.answer("📂 لا توجد لديك مسابقات أو روليت نشطة حالياً.")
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
    my_comps_row = await db.fetch_one("SELECT COUNT(*) AS cnt FROM competitions WHERE created_by = ? AND status IN ('active', 'paused')", (uid,))
    my_rouls_row = await db.fetch_one("SELECT COUNT(*) AS cnt FROM roulettes WHERE created_by = ? AND status IN ('active', 'paused')", (uid,))
    my_comps_cnt = int(my_comps_row["cnt"]) if my_comps_row else 0
    my_rouls_cnt = int(my_rouls_row["cnt"]) if my_rouls_row else 0
    ver_status = "🟢 موثق" if user_row["verified_human"] else "🔵 غير موثق بعد"

    txt = (
        "👤 <b>ملفي الشخصي</b>\n\n"
        f"{format_user_identity(uid, msg.from_user.full_name, msg.from_user.username)}\n"
        f"• حالة التحقق البشري: {ver_status}\n"
        f"• المسابقات النشطة التي أنشأتها: <b>{my_comps_cnt}</b>\n"
        f"• الروليت النشطة التي أنشأتها: <b>{my_rouls_cnt}</b>\n"
        f"• مشاركات المسابقات النشطة: <b>{comp_joins['cnt'] if comp_joins else 0}</b>\n"
        f"• مشاركات الروليت النشطة: <b>{roul_joins['cnt'] if roul_joins else 0}</b>\n"
        f"• الأصوات الممنوحة الحالية: <b>{votes_cast['cnt'] if votes_cast else 0}</b>"
    )
    await msg.answer(txt, parse_mode=ParseMode.HTML)


async def _scalar_count(query: str, params: tuple[Any, ...] = ()) -> int:
    row = await db.fetch_one(query, params)
    if not row:
        return 0
    return int(row[0])


@router.message(F.text == "📊 إحصائيات عامة")
async def menu_public_stats(msg: Message, bot: Bot) -> None:
    if not await guard_user(msg, bot=bot):
        return

    u_cnt = await _scalar_count("SELECT COUNT(*) FROM users")
    c_act = await _scalar_count("SELECT COUNT(*) FROM competitions WHERE status = 'active'")
    r_act = await _scalar_count("SELECT COUNT(*) FROM roulettes WHERE status = 'active'")
    v_cnt = await _scalar_count("SELECT COUNT(*) FROM votes WHERE is_valid = 1")
    r_part = await _scalar_count("SELECT COUNT(*) FROM roulette_participants WHERE is_excluded = 0")
    ver_ok = await _scalar_count("SELECT COUNT(*) FROM verification_sessions WHERE status = 'passed'")
    ban_cnt = await _scalar_count("SELECT COUNT(*) FROM banned_users")

    txt = (
        "📊 <b>إحصائيات NOVA ROULETTE العامة</b>\n\n"
        f"• إجمالي المستخدمين: <b>{u_cnt}</b>\n"
        f"• المسابقات النشطة حالياً: <b>{c_act}</b>\n"
        f"• الروليت النشطة حالياً: <b>{r_act}</b>\n"
        f"• التصويتات النشطة حالياً: <b>{v_cnt}</b>\n"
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
        "1️⃣ <b>إنشاء مسابقة أو روليت:</b> أي مستخدم يمكنه إنشاء مسابقة أو روليت لقناته مباشرة بعد رفع البوت كمشرف فيها.\n"
        "2️⃣ <b>شروط الروليت:</b> اختر شرط الانضمام المطلوب (قناة، مجموعة، تصويت، أو بدون شروط) لينتقل البوت مباشرة إلى الحد الأقصى للمشاركين.\n"
        "3️⃣ <b>تدوير الروليت بدون وقت محدد:</b> الروليت لا تحتاج إلى وقت محدد؛ تبقى مفتوحة حتى يضغط صاحب الروليت على «تدوير الروليت» لإعلان الفائز وحذفها تلقائياً.\n"
        "4️⃣ <b>حماية التصويت:</b> لا يمكن للمتسابق التصويت لنفسه، ويجب على المصوّت الاشتراك في قناة المسابقة؛ وإذا غادرها يُخصم صوته تلقائياً ويُبلغ المتسابق."
    )
    await msg.answer(txt, parse_mode=ParseMode.HTML)


# ==============================================================================
# فحص الصلاحيات (صاحب المسابقة/الروليت + مشرفو البوت + مالك البوت)
# ==============================================================================
async def require_bot_admin(event: Message | CallbackQuery, perm_field: Optional[str] = None) -> Optional[dict[str, Any] | sqlite3.Row]:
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
async def open_admin_panel_cb(cb: CallbackQuery, state: Optional[FSMContext] = None) -> None:
    if state is not None:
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
    ok, reason, _, _, chat_id = await verify_bot_is_admin_in_channel(bot, chat_ref)
    if not ok:
        await msg.answer(f"❌ <b>تعذر اعتماد القناة:</b>\n{e(reason)}\nأرسل قناة أخرى أو صحح صلاحيات البوت ثم أعد الإرسال:", parse_mode=ParseMode.HTML)
        return
    await state.update_data(pub_channel=chat_ref, pub_chat_id=chat_id)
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
        "• <b>تلقائي:</b> يعلن البوت الفائز في القناة فور انتهاء الوقت ويحذف المسابقة من البوت.\n"
        "• <b>يدوي:</b> يرسل البوت لك التقرير وأنت تختار وتعلن الفائز بنفسك ثم تُحذف المسابقة.",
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
    if cb.message and cb.from_user:
        await show_competition_preview(cb.message, state, cb.from_user.id)
    await cb.answer()


@router.message(CreateCompStates.max_participants)
async def comp_step_maxp_num(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit() or int(txt) < 1:
        await msg.answer("⚠️ أدخل رقماً صحيحاً أكبر من 0 أو اضغط «غير محدود».")
        return
    await state.update_data(max_participants=int(txt))
    if msg.from_user:
        await show_competition_preview(msg, state, msg.from_user.id)


async def show_competition_preview(msg: Message, state: FSMContext, user_id: int) -> None:
    data = await state.get_data()
    ts = now_ts()
    dur = int(data["duration_seconds"])
    wmode = data.get("winner_announce_mode", "auto")
    comp_id = await db.execute_write(
        """
        INSERT INTO competitions (
            title, description, media_type, media_file_id, pub_channel, pub_chat_id,
            duration_seconds, started_at, ends_at, winners_count, winner_announce_mode,
            max_participants, require_force_sub, require_captcha, allow_vote_change,
            recheck_sub_on_vote, status, created_by, created_at, updated_at, results_announced
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, 1, 1, ?, 1, 'draft', ?, ?, ?, 0)
        """,
        (
            data["title"],
            data["description"],
            data.get("media_type"),
            data.get("media_file_id"),
            data["pub_channel"],
            data.get("pub_chat_id"),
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
        "• التحقق البشري والاشتراك الإجباري وخصم الصوت عند المغادرة: <b>مفعّل تلقائياً</b>"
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
    if len(parts) != 3 or not parts[2].isdigit() or not cb.from_user:
        await cb.answer("معرف المسابقة غير صالح.", show_alert=True)
        return
    comp_id = int(parts[2])
    comp = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (comp_id,))
    if not comp:
        await cb.answer("المسابقة غير موجودة.", show_alert=True)
        return

    ok, reason, _, _, chat_id = await verify_bot_is_admin_in_channel(bot, comp["pub_channel"])
    if not ok:
        await cb.answer("البوت ليس مشرفاً في القناة!", show_alert=True)
        await cb.message.answer(f"❌ تعذر النشر: {e(reason)}", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
        return

    ts = now_ts()
    ends_at = ts + int(comp["duration_seconds"])
    await db.execute_write(
        """
        UPDATE competitions
        SET status = 'active', pub_chat_id = COALESCE(?, pub_chat_id), started_at = ?, ends_at = ?, updated_at = ?
        WHERE id = ?
        """,
        (chat_id, ts, ends_at, ts, comp_id),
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
    target_chat = channel_target_from_ref(comp["pub_channel"])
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

    await db.log_admin(cb.from_user.id, "create_competition", "competition", str(comp_id), f"نشر مسابقة: {comp['title']}")
    await state.clear()
    await cb.message.edit_text(  # type: ignore[union-attr]
        f"🟢 <b>تم نشر المسابقة بنجاح وجدولة إنهائها تلقائياً!</b>\nرقم المسابقة: <code>{comp_id}</code>",
        parse_mode=ParseMode.HTML,
    )
    await cb.answer("تم النشر!")


# ------------------------------------------------------------------------------
# معالج إنشاء روليت جديدة (اختيار شرط واحد والانتقال مباشرة للحد الأقصى)
# ------------------------------------------------------------------------------
def build_roulette_conditions_keyboard() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🔵 اشتراط قناة", style="primary", callback_data="rwiz:cond:channel"),
        colored_btn("🔵 اشتراط مجموعة", style="primary", callback_data="rwiz:cond:group"),
    )
    b.row(
        colored_btn("🔵 اشتراط تصويت", style="primary", callback_data="rwiz:cond:vote"),
        colored_btn("🟢 بدون شروط", style="success", callback_data="rwiz:cond:clear"),
    )
    return b.as_markup()


async def show_roulette_conditions_menu(msg_or_cb: Message | CallbackQuery, state: FSMContext) -> None:
    await state.set_state(CreateRouletteStates.join_req_choice)
    txt = (
        "📋 <b>شروط الانضمام للروليت</b>\n"
        "اختر الشرط المطلوب للروليت (قناة، مجموعة، تصويت، أو بدون شروط):"
    )
    kb = build_roulette_conditions_keyboard()
    if isinstance(msg_or_cb, CallbackQuery) and msg_or_cb.message:
        await msg_or_cb.message.answer(txt, reply_markup=kb, parse_mode=ParseMode.HTML)
    elif isinstance(msg_or_cb, Message):
        await msg_or_cb.answer(txt, reply_markup=kb, parse_mode=ParseMode.HTML)


async def _move_roul_to_max_participants(msg_or_cb: Message | CallbackQuery, state: FSMContext) -> None:
    await state.set_state(CreateRouletteStates.max_participants)
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🟢 غير محدود", style="success", callback_data="rwiz:maxp:0"))
    txt = "👥 أرسل <b>الحد الأقصى للمشاركين</b> أو اضغط «غير محدود»:"
    if isinstance(msg_or_cb, CallbackQuery) and msg_or_cb.message:
        await msg_or_cb.message.answer(txt, reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    elif isinstance(msg_or_cb, Message):
        await msg_or_cb.answer(txt, reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)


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
    ok, reason, _, _, _ = await verify_bot_is_admin_in_channel(bot, chat_ref)
    if not ok:
        await msg.answer(f"❌ تعذر اعتماد القناة: {e(reason)}\nأعد إرسال قناة صالحة:", parse_mode=ParseMode.HTML)
        return
    await state.update_data(pub_channel=chat_ref, duration_seconds=0)
    await state.set_state(CreateRouletteStates.winners_count)
    await msg.answer("🏅 أرسل <b>عدد الفائزين</b> (رقم صحيح من 1 فأكثر):", parse_mode=ParseMode.HTML)


@router.message(CreateRouletteStates.winners_count)
async def roul_winners(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit() or int(txt) < 1:
        await msg.answer("⚠️ أدخل رقماً صحيحاً يبدأ من 1.")
        return
    await state.update_data(winners_count=int(txt), draw_method="manual")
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
    await state.update_data(
        allow_repeat_winner=v,
        draw_method="manual",
        require_channel=None,
        require_channel_url=None,
        require_group=None,
        require_group_url=None,
        require_vote_code=None,
    )
    await cb.answer()
    await show_roulette_conditions_menu(cb, state)


@router.callback_query(CreateRouletteStates.join_req_choice, F.data.startswith("rwiz:cond:"))
async def roul_conditions_action(cb: CallbackQuery, state: FSMContext) -> None:
    action = (cb.data or "").split(":")[-1]
    await cb.answer()
    if action == "clear":
        await state.update_data(
            require_channel=None,
            require_channel_url=None,
            require_group=None,
            require_group_url=None,
            require_vote_code=None,
        )
        await _move_roul_to_max_participants(cb, state)
    elif action == "channel":
        await state.update_data(require_group=None, require_group_url=None, require_vote_code=None)
        await state.set_state(CreateRouletteStates.join_req_channel)
        await cb.message.answer(  # type: ignore[union-attr]
            "📢 أرسل <b>معرف أو رابط القناة</b> المطلوب الانضمام إليها (تأكد أن البوت مشرف فيها):",
            parse_mode=ParseMode.HTML,
        )
    elif action == "group":
        await state.update_data(require_channel=None, require_channel_url=None, require_vote_code=None)
        await state.set_state(CreateRouletteStates.join_req_group)
        await cb.message.answer(  # type: ignore[union-attr]
            "👥 أرسل <b>معرف أو رابط المجموعة</b> المطلوب الانضمام إليها (تأكد أن البوت مشرف فيها):",
            parse_mode=ParseMode.HTML,
        )
    elif action == "vote":
        await state.update_data(require_channel=None, require_channel_url=None, require_group=None, require_group_url=None)
        await state.set_state(CreateRouletteStates.join_req_vote_code)
        await cb.message.answer(  # type: ignore[union-attr]
            "🗳️ أرسل <b>كود المتسابق</b> المطلوب التصويت له ضمن شروط الروليت\n"
            "مثال: <code>Cb0327k</code>",
            parse_mode=ParseMode.HTML,
        )
    elif action == "done":
        await _move_roul_to_max_participants(cb, state)


@router.message(CreateRouletteStates.join_req_channel)
async def roul_join_req_channel_recv(msg: Message, state: FSMContext, bot: Bot) -> None:
    chat_ref, _, parsed_url = normalize_channel_input((msg.text or "").strip())
    ok, reason, inv, _, _ = await verify_bot_is_admin_in_channel(bot, chat_ref)
    if not ok:
        await msg.answer(f"❌ تعذر اعتماد القناة: {e(reason)}\nأرسل قناة أخرى أو ارفع البوت مشرفاً فيها:", parse_mode=ParseMode.HTML)
        return
    await state.update_data(require_channel=chat_ref, require_channel_url=inv or parsed_url)
    await msg.answer("🟢 تم اعتماد شرط القناة.", parse_mode=ParseMode.HTML)
    await _move_roul_to_max_participants(msg, state)


@router.message(CreateRouletteStates.join_req_group)
async def roul_join_req_group_recv(msg: Message, state: FSMContext, bot: Bot) -> None:
    chat_ref, _, parsed_url = normalize_channel_input((msg.text or "").strip())
    ok, reason, inv, _, _ = await verify_bot_is_admin_in_channel(bot, chat_ref)
    if not ok:
        await msg.answer(f"❌ تعذر اعتماد المجموعة: {e(reason)}\nأرسل مجموعة أخرى أو ارفع البوت مشرفاً فيها:", parse_mode=ParseMode.HTML)
        return
    await state.update_data(require_group=chat_ref, require_group_url=inv or parsed_url)
    await msg.answer("🟢 تم اعتماد شرط المجموعة.", parse_mode=ParseMode.HTML)
    await _move_roul_to_max_participants(msg, state)


@router.message(CreateRouletteStates.join_req_vote_code)
async def roul_join_req_vote_code_recv(msg: Message, state: FSMContext) -> None:
    code_val = (msg.text or "").strip()
    if not code_val:
        await msg.answer("⚠️ يرجى إرسال كود متسابق صحيح.")
        return
    part = await db.find_participant_by_code(code_val)
    if not part:
        await msg.answer(
            "⚠️ لم يتم العثور على متسابق نشط بهذا الكود. تأكد من كتابة الكود الصحيح أو أرسل كوداً آخر:",
            parse_mode=ParseMode.HTML,
        )
        return
    await state.update_data(require_vote_code=get_participant_code(part))
    await msg.answer("🟢 تم اعتماد شرط التصويت.", parse_mode=ParseMode.HTML)
    await _move_roul_to_max_participants(msg, state)


@router.callback_query(CreateRouletteStates.max_participants, F.data == "rwiz:maxp:0")
async def roul_maxp_unlim(cb: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(max_participants=None)
    if cb.message and cb.from_user:
        await show_roulette_preview(cb.message, state, cb.from_user.id)
    await cb.answer()


@router.message(CreateRouletteStates.max_participants)
async def roul_maxp_num(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit() or int(txt) < 1:
        await msg.answer("⚠️ أدخل رقماً صحيحاً أكبر من 0 أو اضغط «غير محدود».")
        return
    await state.update_data(max_participants=int(txt))
    if msg.from_user:
        await show_roulette_preview(msg, state, msg.from_user.id)


async def show_roulette_preview(msg: Message, state: FSMContext, user_id: int) -> None:
    data = await state.get_data()
    ts = now_ts()
    req_code = data.get("require_vote_code")
    req_ch = data.get("require_channel")
    req_ch_url = data.get("require_channel_url")
    req_gr = data.get("require_group")
    req_gr_url = data.get("require_group_url")

    rid = await db.execute_write(
        """
        INSERT INTO roulettes (
            title, description, prize_text, media_type, media_file_id, pub_channel,
            duration_seconds, started_at, ends_at, winners_count, max_participants,
            draw_method, allow_repeat_winner, require_vote_code,
            require_channel, require_channel_url, require_group, require_group_url,
            require_force_sub, require_captcha,
            status, created_by, created_at, updated_at, results_announced
        ) VALUES (?, ?, ?, ?, ?, ?, 0, NULL, NULL, ?, ?, 'manual', ?, ?, ?, ?, ?, ?, 1, 1, 'draft', ?, ?, ?, 0)
        """,
        (
            data["title"],
            data["description"],
            data["prize_text"],
            data.get("media_type"),
            data.get("media_file_id"),
            data["pub_channel"],
            int(data["winners_count"]),
            data.get("max_participants"),
            int(data.get("allow_repeat_winner", 0)),
            req_code,
            req_ch,
            req_ch_url,
            req_gr,
            req_gr_url,
            user_id,
            ts,
            ts,
        ),
    )
    await state.set_state(CreateRouletteStates.preview)
    max_p_txt = str(data["max_participants"]) if data.get("max_participants") else "∞"
    cond_summary: list[str] = []
    if req_ch:
        cond_summary.append(f"قناة ({req_ch})")
    if req_gr:
        cond_summary.append(f"مجموعة ({req_gr})")
    if req_code:
        cond_summary.append("تصويت")
    cond_txt = " + ".join(cond_summary) if cond_summary else "لا يوجد"

    txt = (
        "🔎 <b>معاينة الروليت قبل النشر</b>\n\n"
        f"• الاسم: <b>{e(data['title'])}</b>\n"
        f"• الوصف: {e(data['description'])}\n"
        f"• الجائزة: <b>{e(data['prize_text'])}</b>\n"
        f"• الشروط: <b>{e(cond_txt)}</b>\n"
        f"• القناة: <code>{e(data['pub_channel'])}</code>\n"
        "• التدوير: <b>يدوي عند ضغط «تدوير الروليت» (بدون وقت محدد)</b>\n"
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
    await cb.message.edit_text("🔵 تم إلغاء الروليت.", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
    await cb.answer()


@router.callback_query(CreateRouletteStates.preview, F.data.startswith("rwiz:publish:"))
async def roul_publish(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not cb.from_user:
        return
    rid = int((cb.data or "").split(":")[-1])
    roul = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    if not roul:
        await cb.answer("الروليت غير موجودة.", show_alert=True)
        return

    ok, reason, _, _, _ = await verify_bot_is_admin_in_channel(bot, roul["pub_channel"])
    if not ok:
        await cb.answer("البوت ليس مشرفاً في القناة!", show_alert=True)
        await cb.message.answer(f"❌ تعذر النشر: {e(reason)}", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
        return

    ts = now_ts()
    await db.execute_write(
        "UPDATE roulettes SET status = 'active', duration_seconds = 0, ends_at = NULL, started_at = ?, updated_at = ? WHERE id = ?",
        (ts, ts, rid),
    )
    roul = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,)) or roul

    me = await bot.get_me()
    ch_title = await resolve_channel_display_name(bot, roul["pub_channel"])
    req_code = (roul["require_vote_code"] or "").strip() if roul["require_vote_code"] else ""
    vote_url = await resolve_vote_condition_deep_link(bot, req_code) if req_code else None

    kb = build_roulette_join_keyboard(
        bot_username=me.username or "",
        roulette_id=rid,
        vote_url=vote_url,
        vote_code=req_code or None,
    )
    cap = build_roulette_channel_post_text(
        roul=roul,
        participants_count=0,
        channel_title=ch_title,
        vote_url=vote_url,
    )

    target_chat = channel_target_from_ref(roul["pub_channel"])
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

    await db.log_admin(cb.from_user.id, "create_roulette", "roulette", str(rid), f"نشر روليت: {roul['title']}")
    await state.clear()
    await cb.message.edit_text("🟢 <b>تم نشر الروليت بنجاح! اضغط «تدوير الروليت» عندما تريد إعلان الفائز.</b>", parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
    await cb.answer("تم النشر!")


# ------------------------------------------------------------------------------
# إدارة المسابقات النشطة (تُحذف تلقائياً بمجرد انتهائها وإعلان الفائز)
# ------------------------------------------------------------------------------
@router.callback_query(F.data == "adm:list_comps")
async def adm_list_comps(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_competitions") or not cb.message:
        return
    comps = await db.fetch_all("SELECT * FROM competitions WHERE status IN ('active', 'paused') ORDER BY id DESC LIMIT 12")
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
    await cb.message.edit_text("📋 <b>المسابقات النشطة حالياً:</b>", reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("acomp:view:"))
async def acomp_view(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c:
        await cb.answer("تم إنهاء هذه المسابقة وحذفها من البوت مسبقاً.", show_alert=True)
        return
    if not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ هذه المسابقة ليست لك.", show_alert=True)
        return

    p_cnt = await _scalar_count(
        "SELECT COUNT(*) FROM competition_participants WHERE competition_id = ? AND is_disqualified = 0",
        (cid,),
    )
    v_cnt = await _scalar_count(
        "SELECT COUNT(*) FROM votes WHERE competition_id = ? AND is_valid = 1",
        (cid,),
    )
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
        f"• المشاركون: <b>{p_cnt}</b> | الأصوات: <b>{v_cnt}</b>"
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
    await refresh_competition_announcement_post(bot, cid)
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
        p_code = get_participant_code(p)
        b.row(
            colored_btn(
                f"🟢 إعلان فائز: #{p_code} {p['display_name'][:16]} ({p['votes_count']} صوت)",
                style="success",
                callback_data=f"acomp:setwin:{cid}:{p['id']}",
            )
        )
    b.row(colored_btn("🔵 رجوع للمسابقة", style="primary", callback_data=f"acomp:view:{cid}"))
    await cb.message.edit_text(
        f"🏅 <b>اختر المتسابق لإعلانه فائزاً في المسابقة #{cid} (سيتم حذف المسابقة من البوت بعد الإعلان):</b>",
        reply_markup=b.as_markup(),
        parse_mode=ParseMode.HTML,
    )
    await cb.answer()


@router.callback_query(F.data.startswith("acomp:setwin:"))
async def acomp_set_winner(cb: CallbackQuery, bot: Bot) -> None:
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    parts = (cb.data or "").split(":")
    cid = int(parts[2])
    pid = int(parts[3])
    ok, info = await announce_specific_competition_winner(bot, cid, pid, cb.from_user.id)
    await cb.answer(info, show_alert=True)
    if ok:
        try:
            await cb.message.edit_text("🏁 تم إعلان الفائز وحذف المسابقة من البوت بنجاح.")
        except Exception:
            pass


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
    ok, info = await db.delete_competition_completely(cid, cb.from_user.id)
    await cb.answer(info, show_alert=True)
    if ok:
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
            _, info = await finalize_competition(bot, cid, msg.from_user.id)
            await msg.answer(f"🏁 {info}")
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
    if not await guard_user(cb, bot=bot) or not cb.from_user or not cb.message:
        return
    cid = int((cb.data or "").split(":")[-1])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if not c or not await db.can_manage_competition(cb.from_user.id, c):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    mode = c["winner_announce_mode"] or "auto"
    ok, info = await finalize_competition(bot, cid, cb.from_user.id)
    await cb.answer(info, show_alert=True)
    if ok and mode == "auto":
        try:
            await cb.message.edit_text("🏁 تم إنهاء المسابقة وإعلان الفائز وحذفها من البوت بنجاح.")
        except Exception:
            pass
    elif ok:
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
async def acomp_edit_title_save(msg: Message, state: FSMContext, bot: Bot) -> None:
    new_t = (msg.text or "").strip()
    if len(new_t) < 2:
        await msg.answer("⚠️ عنوان غير صالح.")
        return
    data = await state.get_data()
    cid = int(data["target_comp_id"])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if c and msg.from_user and await db.can_manage_competition(msg.from_user.id, c):
        await db.execute_write("UPDATE competitions SET title = ?, updated_at = ? WHERE id = ?", (new_t, now_ts(), cid))
        await refresh_competition_announcement_post(bot, cid)
        await db.log_admin(msg.from_user.id, "edit_comp_title", "competition", str(cid), f"العنوان الجديد: {new_t}")
        await msg.answer("🟢 تم تحديث عنوان المسابقة ومنشور القناة.")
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
async def acomp_edit_desc_save(msg: Message, state: FSMContext, bot: Bot) -> None:
    new_d = (msg.text or "").strip()
    if len(new_d) < 2:
        await msg.answer("⚠️ نص غير صالح.")
        return
    data = await state.get_data()
    cid = int(data["target_comp_id"])
    c = await db.fetch_one("SELECT * FROM competitions WHERE id = ?", (cid,))
    if c and msg.from_user and await db.can_manage_competition(msg.from_user.id, c):
        await db.execute_write("UPDATE competitions SET description = ?, updated_at = ? WHERE id = ?", (new_d, now_ts(), cid))
        await refresh_competition_announcement_post(bot, cid)
        await db.log_admin(msg.from_user.id, "edit_comp_desc", "competition", str(cid), "تحديث وصف المسابقة")
        await msg.answer("🟢 تم تحديث وصف المسابقة ومنشور القناة.")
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
        p_code = get_participant_code(p)
        st = "🚫 مستبعد" if p["is_disqualified"] else "🟢 نشط"
        u_txt = f"@{str(p['username']).lstrip('@')}" if p["username"] else "بدون يوزر"
        p_link = clickable_user_link(int(p["user_id"]), p["display_name"])
        lines.append(
            f"• #{e(p_code)} <b>{p_link}</b> | <code>{p['user_id']}</code> | {e(u_txt)} | الأصوات: <b>{p['votes_count']}</b> | {st}"
        )
        if not p["is_disqualified"]:
            b.row(
                colored_btn(
                    f"🔵 استبعاد #{p_code} {p['display_name'][:18]}",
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
        "UPDATE votes SET is_valid = 0, invalid_reason = 'disqualified' WHERE competition_id = ? AND participant_id = ?",
        (cid, pid),
    )
    if post_batcher:
        post_batcher.schedule_update(cid, pid)
    await db.log_admin(cb.from_user.id, "disqualify_participant", "participant", str(pid), f"استبعاد مشارك في مسابقة {cid}")
    await cb.answer("تم استبعاد المشارك وتصفير أصواته وتحديث منشوره.", show_alert=True)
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
               cp.contestant_number, cp.contestant_code, cp.display_name AS part_name, cp.user_id AS part_uid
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
        p_code = get_participant_code(r)
        voter_label = r["first_name"] or f"User {r['voter_user_id']}"
        voter_link = clickable_user_link(int(r["voter_user_id"]), voter_label)
        part_link = clickable_user_link(int(r["part_uid"]), r["part_name"])
        lines.append(
            f"• <code>{r['voter_user_id']}</code> (<b>{voter_link}</b>) ➡️ #{e(p_code)} <b>{part_link}</b>"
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
# إدارة الروليت النشطة (تدوير يدوي بدون وقت محدد)
# ------------------------------------------------------------------------------
@router.callback_query(F.data == "adm:list_rouls")
async def adm_list_rouls(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_roulettes") or not cb.message:
        return
    rouls = await db.fetch_all("SELECT * FROM roulettes WHERE status IN ('active', 'paused') ORDER BY id DESC LIMIT 12")
    if not rouls:
        b = InlineKeyboardBuilder()
        b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
        await cb.message.edit_text("🌀 <b>لا توجد روليت نشطة حالياً في البوت.</b>", reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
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
        await cb.answer("تم تدوير هذه الروليت وحذفها من البوت مسبقاً.", show_alert=True)
        return
    if not await db.can_manage_roulette(cb.from_user.id, r):
        await cb.answer("⛔ هذه الروليت ليست لك.", show_alert=True)
        return

    p_cnt = await _scalar_count(
        "SELECT COUNT(*) FROM roulette_participants WHERE roulette_id = ? AND is_excluded = 0",
        (rid,),
    )
    max_txt = str(r["max_participants"]) if r["max_participants"] is not None else "∞"
    cond_list: list[str] = []
    if r["require_channel"]:
        cond_list.append(f"قناة: {r['require_channel']}")
    if r["require_group"]:
        cond_list.append(f"مجموعة: {r['require_group']}")
    if r["require_vote_code"]:
        cond_list.append("شرط تصويت مفعل")
    cond_txt = " | ".join(cond_list) if cond_list else "لا يوجد"

    txt = (
        f"🎡 <b>إدارة الروليت #{rid}</b>\n\n"
        f"• العنوان: <b>{e(r['title'])}</b>\n"
        f"• صاحب الروليت: {clickable_user_link(int(r['created_by']), str(r['created_by']))}\n"
        f"• الجائزة: <b>{e(r['prize_text'])}</b>\n"
        f"• الشروط: <b>{e(cond_txt)}</b>\n"
        "• التدوير: <b>يدوي عند الضغط على تدوير الروليت</b>\n"
        f"• الحالة: <code>{r['status']}</code>\n"
        f"• المشاركون: <b>{p_cnt}/{max_txt}</b>"
    )
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🟢 تدوير الروليت وإعلان الفائز", style="success", callback_data=f"aroul:draw:{rid}"))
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
    r = await db.fetch_one("SELECT * FROM roulettes WHERE id = ?", (rid,))
    if not r or not await db.can_manage_roulette(cb.from_user.id, r):
        await cb.answer("⛔ غير مسموح.", show_alert=True)
        return
    ok, info = await db.delete_roulette_completely(rid, cb.from_user.id)
    await cb.answer(info, show_alert=True)
    if ok:
        try:
            await cb.message.edit_text("🗑️ تم حذف الروليت بنجاح.")
        except Exception:
            pass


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
            await cb.message.edit_text("🟢 تم تدوير الروليت وإعلان الفائز وحذف الروليت بنجاح.")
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
        st = "🚫 مستبعد" if p["is_excluded"] else "🟢 مؤهل"
        u_txt = f"@{str(p['username']).lstrip('@')}" if p["username"] else "بدون يوزر"
        p_link = clickable_user_link(int(p["user_id"]), p["display_name"])
        lines.append(f"• <b>{p_link}</b> | <code>{p['user_id']}</code> | {e(u_txt)} | {st}")
        if not p["is_excluded"]:
            b.row(colored_btn(f"🔵 استبعاد {p['display_name'][:18]}", style="primary", callback_data=f"aroul:excl:{rid}:{p['id']}"))
    b.row(colored_btn("🔵 رجوع للروليت", style="primary", callback_data=f"aroul:view:{rid}"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("aroul:excl:"))
async def aroul_exclude_part(cb: CallbackQuery, bot: Bot) -> None:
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
    await cb.answer("تم استبعاد المشارك من الروليت.", show_alert=True)
    await aroul_parts(cb, bot)


# ------------------------------------------------------------------------------
# القنوات والمجموعات والمشرفون والمشاركون والأصوات والفائزون والصيانة والإعدادات
# ------------------------------------------------------------------------------
@router.callback_query(F.data == "adm:channels")
async def adm_channels(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_channels") or not cb.message:
        return
    chs = await db.fetch_all("SELECT * FROM required_channels ORDER BY id ASC")
    grs = await db.fetch_all("SELECT * FROM required_groups ORDER BY id ASC")
    lines = ["📢 <b>إدارة قنوات ومجموعات الاشتراك الإجباري:</b>\n", "<b>القنوات:</b>"]
    for c in chs:
        st = "🟢 مفعلة" if c["is_active"] else "🔵 معطلة"
        lines.append(f"• #{c['id']} <b>{e(c['title'])}</b> (<code>{e(c['chat_id'])}</code>) - {st}")
    lines.append("\n<b>المجموعات:</b>")
    for g in grs:
        st = "🟢 مفعلة" if g["is_active"] else "🔵 معطلة"
        lines.append(f"• #{g['id']} <b>{e(g['title'])}</b> (<code>{e(g['chat_id'])}</code>) - {st}")

    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🟢 إضافة قناة", style="success", callback_data="adm:add_ch"),
        colored_btn("🔵 إضافة مجموعة", style="primary", callback_data="adm:add_gr"),
    )
    for c in chs:
        b.row(
            colored_btn(f"🔁 قناة #{c['id']} ({c['title'][:15]})", style="primary", callback_data=f"adm:tog_ch:{c['id']}"),
            colored_btn(f"🗑️ حذف #{c['id']}", style="primary", callback_data=f"adm:del_ch:{c['id']}"),
        )
    for g in grs:
        b.row(
            colored_btn(f"🔁 مجموعة #{g['id']} ({g['title'][:15]})", style="primary", callback_data=f"adm:tog_gr:{g['id']}"),
            colored_btn(f"🗑️ حذف #{g['id']}", style="primary", callback_data=f"adm:del_gr:{g['id']}"),
        )
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "adm:add_ch")
async def adm_add_ch_ask(cb: CallbackQuery, state: FSMContext) -> None:
    if not await require_bot_admin(cb, "can_manage_channels") or not cb.message:
        return
    await state.set_state(AdminActionStates.add_channel_ref)
    await cb.message.answer("📢 أرسل معرف القناة (مثال: <code>@channel</code> أو <code>-100...</code>) بعد رفع البوت مشرفاً فيها:", parse_mode=ParseMode.HTML)
    await cb.answer()


@router.message(AdminActionStates.add_channel_ref)
async def adm_add_ch_save(msg: Message, state: FSMContext, bot: Bot) -> None:
    if not msg.from_user:
        return
    chat_ref, _, _ = normalize_channel_input((msg.text or "").strip())
    ok, reason, inv, title, _ = await verify_bot_is_admin_in_channel(bot, chat_ref)
    if not ok:
        await msg.answer(f"❌ تعذر إضافة القناة: {e(reason)}", parse_mode=ParseMode.HTML)
        await state.clear()
        return
    await db.execute_write(
        """
        INSERT INTO required_channels (chat_id, title, invite_link, is_active, created_at)
        VALUES (?, ?, ?, 1, ?)
        ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title, invite_link = COALESCE(excluded.invite_link, required_channels.invite_link), is_active = 1
        """,
        (chat_ref, title, inv, now_ts()),
    )
    await db.log_admin(msg.from_user.id, "add_required_channel", "channel", chat_ref, f"إضافة قناة {title}")
    await state.clear()
    await msg.answer(f"🟢 تم إضافة القناة <b>{e(title)}</b> وتفعيل التحقق من الاشتراك فيها.", parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "adm:add_gr")
async def adm_add_gr_ask(cb: CallbackQuery, state: FSMContext) -> None:
    if not await require_bot_admin(cb, "can_manage_channels") or not cb.message:
        return
    await state.set_state(AdminActionStates.add_group_ref)
    await cb.message.answer("👥 أرسل معرف المجموعة (مثال: <code>@group</code> أو <code>-100...</code>) بعد رفع البوت مشرفاً فيها:", parse_mode=ParseMode.HTML)
    await cb.answer()


@router.message(AdminActionStates.add_group_ref)
async def adm_add_gr_save(msg: Message, state: FSMContext, bot: Bot) -> None:
    if not msg.from_user:
        return
    chat_ref, _, _ = normalize_channel_input((msg.text or "").strip())
    ok, reason, inv, title, _ = await verify_bot_is_admin_in_channel(bot, chat_ref)
    if not ok:
        await msg.answer(f"❌ تعذر إضافة المجموعة: {e(reason)}", parse_mode=ParseMode.HTML)
        await state.clear()
        return
    await db.execute_write(
        """
        INSERT INTO required_groups (chat_id, title, invite_link, is_active, created_at)
        VALUES (?, ?, ?, 1, ?)
        ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title, invite_link = COALESCE(excluded.invite_link, required_groups.invite_link), is_active = 1
        """,
        (chat_ref, title, inv, now_ts()),
    )
    await db.log_admin(msg.from_user.id, "add_required_group", "group", chat_ref, f"إضافة مجموعة {title}")
    await state.clear()
    await msg.answer(f"🟢 تم إضافة المجموعة <b>{e(title)}</b> وتفعيل التحقق من الاشتراك فيها.", parse_mode=ParseMode.HTML)


@router.callback_query(F.data.startswith("adm:tog_ch:"))
async def adm_tog_ch(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_channels"):
        return
    cid = int((cb.data or "").split(":")[-1])
    await db.execute_write("UPDATE required_channels SET is_active = CASE WHEN is_active = 1 THEN 0 ELSE 1 END WHERE id = ?", (cid,))
    await adm_channels(cb)


@router.callback_query(F.data.startswith("adm:del_ch:"))
async def adm_del_ch(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_channels"):
        return
    cid = int((cb.data or "").split(":")[-1])
    await db.execute_write("DELETE FROM required_channels WHERE id = ?", (cid,))
    await adm_channels(cb)


@router.callback_query(F.data.startswith("adm:tog_gr:"))
async def adm_tog_gr(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_channels"):
        return
    gid = int((cb.data or "").split(":")[-1])
    await db.execute_write("UPDATE required_groups SET is_active = CASE WHEN is_active = 1 THEN 0 ELSE 1 END WHERE id = ?", (gid,))
    await adm_channels(cb)


@router.callback_query(F.data.startswith("adm:del_gr:"))
async def adm_del_gr(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_channels"):
        return
    gid = int((cb.data or "").split(":")[-1])
    await db.execute_write("DELETE FROM required_groups WHERE id = ?", (gid,))
    await adm_channels(cb)


@router.callback_query(F.data == "adm:admins")
async def adm_admins_menu(cb: CallbackQuery) -> None:
    adm = await require_bot_admin(cb)
    if not adm or not cb.message:
        return
    rows = await db.fetch_all("SELECT a.*, u.first_name, u.username FROM admins a LEFT JOIN users u ON u.user_id = a.user_id")
    lines = ["👮 <b>قائمة المشرفين:</b>\n"]
    b = InlineKeyboardBuilder()
    for r in rows:
        lines.append(f"• <code>{r['user_id']}</code> ({e(r['first_name'] or '')}) — الرتبة: <code>{r['role']}</code>")
        if adm["role"] == "owner" and int(r["user_id"]) != OWNER_ID:
            b.row(colored_btn(f"🔵 إزالة المشرف {r['user_id']}", style="primary", callback_data=f"adm:rm_adm:{r['user_id']}"))
    if adm["role"] == "owner":
        b.row(colored_btn("🟢 إضافة مشرف جديد", style="success", callback_data="adm:add_adm"))
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "adm:add_adm")
async def adm_add_adm_ask(cb: CallbackQuery, state: FSMContext) -> None:
    adm = await require_bot_admin(cb)
    if not adm or adm["role"] != "owner" or not cb.message:
        await cb.answer("⛔ مخصص للمالك الأساسي فقط.", show_alert=True)
        return
    await state.set_state(AdminActionStates.add_admin_id)
    await cb.message.answer("👮 أرسل <b>معرف المستخدم (User ID)</b> لإضافته كمشرف:", parse_mode=ParseMode.HTML)
    await cb.answer()


@router.message(AdminActionStates.add_admin_id)
async def adm_add_adm_save(msg: Message, state: FSMContext) -> None:
    if not msg.from_user or msg.from_user.id != OWNER_ID:
        await state.clear()
        return
    txt = (msg.text or "").strip()
    if not txt.isdigit():
        await msg.answer("⚠️ أرسل رقماً صحيحاً لمعرف المستخدم.")
        return
    uid = int(txt)
    ts = now_ts()
    await db.execute_write(
        "INSERT OR IGNORE INTO users (user_id, username, first_name, last_name, created_at, last_seen_at) VALUES (?, '', 'مشرف', '', ?, ?)",
        (uid, ts, ts),
    )
    await db.execute_write(
        """
        INSERT INTO admins (
            user_id, role, can_manage_competitions, can_manage_roulettes,
            can_manage_channels, can_manage_votes, can_ban_users, added_by, created_at
        ) VALUES (?, 'moderator', 1, 1, 1, 1, 1, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET role = 'moderator'
        """,
        (uid, msg.from_user.id, ts),
    )
    await db.log_admin(msg.from_user.id, "add_admin", "admin", str(uid), "ترقية إلى مشرف")
    await state.clear()
    await msg.answer(f"🟢 تم إضافة المستخدم <code>{uid}</code> كمشرف بنجاح.", parse_mode=ParseMode.HTML)


@router.callback_query(F.data.startswith("adm:rm_adm:"))
async def adm_rm_adm(cb: CallbackQuery) -> None:
    adm = await require_bot_admin(cb)
    if not adm or adm["role"] != "owner" or not cb.from_user:
        await cb.answer("⛔ مخصص للمالك الأساسي.", show_alert=True)
        return
    uid = int((cb.data or "").split(":")[-1])
    if uid == OWNER_ID:
        await cb.answer("لا يمكن إزالة المالك الأساسي.", show_alert=True)
        return
    await db.execute_write("DELETE FROM admins WHERE user_id = ?", (uid,))
    await db.log_admin(cb.from_user.id, "remove_admin", "admin", str(uid), "إزالة صلاحيات المشرف")
    await cb.answer("تمت إزالة المشرف.")
    await adm_admins_menu(cb)


@router.callback_query(F.data == "adm:participants")
async def adm_participants_overview(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb) or not cb.message:
        return
    c_parts = await db.fetch_all(
        """
        SELECT cp.*, c.title AS comp_title
        FROM competition_participants cp
        JOIN competitions c ON c.id = cp.competition_id
        ORDER BY cp.id DESC LIMIT 12
        """
    )
    r_parts = await db.fetch_all(
        """
        SELECT rp.*, r.title AS roul_title
        FROM roulette_participants rp
        JOIN roulettes r ON r.id = rp.roulette_id
        ORDER BY rp.id DESC LIMIT 12
        """
    )
    lines = ["👥 <b>إدارة المشاركين:</b>\n", "<b>مشاركو المسابقات:</b>"]
    for p in c_parts:
        p_code = get_participant_code(p)
        st = "مستبعد" if p["is_disqualified"] else "نشط"
        p_link = clickable_user_link(int(p["user_id"]), p["display_name"])
        lines.append(
            f"• #{e(p_code)} <b>{p_link}</b> (<code>{p['user_id']}</code>) في <i>{e(p['comp_title'])}</i> — الأصوات: {p['votes_count']} ({st})"
        )
    lines.append("\n<b>مشاركو الروليت:</b>")
    for p in r_parts:
        st = "مستبعد" if p["is_excluded"] else "مؤهل"
        p_link = clickable_user_link(int(p["user_id"]), p["display_name"])
        lines.append(f"• <b>{p_link}</b> (<code>{p['user_id']}</code>) في <i>{e(p['roul_title'])}</i> ({st})")

    b = InlineKeyboardBuilder()
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "adm:votes")
async def adm_votes_overview(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_manage_votes") or not cb.message:
        return
    rows = await db.fetch_all(
        """
        SELECT v.id, v.voter_user_id, v.is_valid, cp.contestant_number, cp.contestant_code, cp.display_name, c.title
        FROM votes v
        JOIN competition_participants cp ON cp.id = v.participant_id
        JOIN competitions c ON c.id = v.competition_id
        ORDER BY v.id DESC LIMIT 15
        """
    )
    b = InlineKeyboardBuilder()
    lines = ["🗳️ <b>إدارة الأصوات والمصوتين:</b>\n"]
    for r in rows:
        p_code = get_participant_code(r)
        st = "🟢 صالح" if r["is_valid"] else "🔴 ملغي"
        lines.append(
            f"• صوت #{r['id']} | المصوت: <code>{r['voter_user_id']}</code> ➡️ #{e(p_code)} {e(r['display_name'])} ({st})"
        )
        if r["is_valid"]:
            b.row(colored_btn(f"🔵 حذف صوت #{r['id']}", style="primary", callback_data=f"adm:del_vote_glob:{r['id']}"))
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("adm:del_vote_glob:"))
async def adm_del_vote_glob(cb: CallbackQuery, bot: Bot) -> None:
    if not await require_bot_admin(cb, "can_manage_votes") or not cb.from_user:
        return
    vote_id = int((cb.data or "").split(":")[-1])
    ok, msg_txt, comp_id, pid = await db.admin_delete_vote(vote_id, cb.from_user.id)
    if ok and comp_id and pid and post_batcher:
        post_batcher.schedule_update(comp_id, pid)
    await cb.answer(msg_txt, show_alert=True)
    await adm_votes_overview(cb)


@router.callback_query(F.data == "adm:past_winners")
async def adm_past_winners(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb) or not cb.message:
        return
    r_win = await db.fetch_all("SELECT * FROM roulette_winners ORDER BY id DESC LIMIT 12")
    lines = ["🏅 <b>الفائزون السابقون في الروليت:</b>\n"]
    for w in r_win:
        w_link = clickable_user_link(int(w["user_id"]), w["display_name"])
        lines.append(f"• روليت #{w['roulette_id']} | <b>{w_link}</b> (<code>{w['user_id']}</code>) — #{w['rank_order']}")
    if len(lines) == 1:
        lines.append("لا توجد سجلات فائزين بعد.")
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "adm:stats")
async def adm_stats(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb) or not cb.message:
        return
    u_cnt = await _scalar_count("SELECT COUNT(*) FROM users")
    c_act = await _scalar_count("SELECT COUNT(*) FROM competitions WHERE status = 'active'")
    r_act = await _scalar_count("SELECT COUNT(*) FROM roulettes WHERE status = 'active'")
    v_ok = await _scalar_count("SELECT COUNT(*) FROM votes WHERE is_valid = 1")
    v_inv = await _scalar_count("SELECT COUNT(*) FROM votes WHERE is_valid = 0")
    ver_ok = await _scalar_count("SELECT COUNT(*) FROM verification_sessions WHERE status = 'passed'")
    ver_fail = await _scalar_count("SELECT COUNT(*) FROM verification_sessions WHERE status = 'failed'")
    ban_cnt = await _scalar_count("SELECT COUNT(*) FROM banned_users")
    txt = (
        "📊 <b>تقرير الإحصائيات التفصيلي</b>\n\n"
        f"• المستخدمون: <b>{u_cnt}</b>\n"
        f"• المسابقات النشطة: <b>{c_act}</b>\n"
        f"• الروليت النشطة: <b>{r_act}</b>\n"
        f"• الأصوات الصالحة: <b>{v_ok}</b> | الملغاة: <b>{v_inv}</b>\n"
        f"• التحقق الناجح: <b>{ver_ok}</b> | الفاشل: <b>{ver_fail}</b>\n"
        f"• المحظورون: <b>{ban_cnt}</b>"
    )
    b = InlineKeyboardBuilder()
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text(txt, reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "adm:bans")
async def adm_bans_menu(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb, "can_ban_users") or not cb.message:
        return
    bans = await db.fetch_all("SELECT * FROM banned_users ORDER BY banned_at DESC LIMIT 15")
    lines = ["🚫 <b>إدارة الحظر:</b>\n"]
    for x in bans:
        lines.append(f"• <code>{x['user_id']}</code> — السبب: {e(x['reason'] or 'غير محدد')}")
    if not bans:
        lines.append("لا يوجد مستخدمون محظورون حالياً.")
    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🔵 حظر مستخدم", style="primary", callback_data="adm:ban_ask"),
        colored_btn("🟢 إلغاء حظر مستخدم", style="success", callback_data="adm:unban_ask"),
    )
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text("\n".join(lines), reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data == "adm:ban_ask")
async def adm_ban_id_ask(cb: CallbackQuery, state: FSMContext) -> None:
    if not await require_bot_admin(cb, "can_ban_users") or not cb.message:
        return
    await state.set_state(AdminActionStates.ban_user_id)
    await cb.message.answer("🚫 أرسل <b>معرف المستخدم (User ID)</b> المراد حظره:", parse_mode=ParseMode.HTML)
    await cb.answer()


@router.message(AdminActionStates.ban_user_id)
async def adm_ban_id_recv(msg: Message, state: FSMContext) -> None:
    txt = (msg.text or "").strip()
    if not txt.isdigit():
        await msg.answer("⚠️ أرسل رقماً صحيحاً لمعرف المستخدم.")
        return
    await state.update_data(ban_target_id=int(txt))
    await state.set_state(AdminActionStates.ban_reason)
    await msg.answer("📝 أرسل <b>سبب الحظر</b>:", parse_mode=ParseMode.HTML)


@router.message(AdminActionStates.ban_reason)
async def adm_ban_reason_save(msg: Message, state: FSMContext) -> None:
    if not msg.from_user:
        return
    reason = (msg.text or "").strip() or "مخالفة القوانين"
    data = await state.get_data()
    tid = int(data["ban_target_id"])
    ok, info = await db.ban_user(tid, msg.from_user.id, reason)
    await state.clear()
    await msg.answer(f"{'🟢' if ok else '❌'} {e(info)}", parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "adm:unban_ask")
async def adm_unban_ask(cb: CallbackQuery, state: FSMContext) -> None:
    if not await require_bot_admin(cb, "can_ban_users") or not cb.message:
        return
    await state.set_state(AdminActionStates.unban_user_id)
    await cb.message.answer("🟢 أرسل <b>معرف المستخدم (User ID)</b> لإلغاء حظره:", parse_mode=ParseMode.HTML)
    await cb.answer()


@router.message(AdminActionStates.unban_user_id)
async def adm_unban_save(msg: Message, state: FSMContext) -> None:
    if not msg.from_user:
        return
    txt = (msg.text or "").strip()
    if not txt.isdigit():
        await msg.answer("⚠️ أرسل رقماً صحيحاً.")
        return
    ok, info = await db.unban_user(int(txt), msg.from_user.id)
    await state.clear()
    await msg.answer(f"{'🟢' if ok else '❌'} {e(info)}", parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "adm:maintenance")
async def adm_maintenance_toggle(cb: CallbackQuery) -> None:
    adm = await require_bot_admin(cb)
    if not adm or not cb.from_user:
        return
    cur = await db.get_setting("maintenance_mode", "0")
    nxt = "0" if cur == "1" else "1"
    await db.set_setting("maintenance_mode", nxt)
    await db.log_admin(cb.from_user.id, "toggle_maintenance", "system", "maintenance_mode", f"الحالة الجديدة={nxt}")
    state_txt = "مُفعّل 🔧" if nxt == "1" else "مُعطّل 🟢"
    await cb.answer(f"تم تحديث وضع الصيانة: {state_txt}", show_alert=True)
    await open_admin_panel_cb(cb)


@router.callback_query(F.data == "adm:settings")
async def adm_settings_menu(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb) or not cb.message:
        return
    fsub = await db.get_setting("global_force_sub", "1")
    cap = await db.get_setting("global_captcha", "1")
    maint = await db.get_setting("maintenance_mode", "0")
    txt = (
        "⚙️ <b>إعدادات البوت العامة:</b>\n\n"
        f"• الاشتراك الإجباري العام: <b>{'🟢 مفعّل' if fsub == '1' else '🔵 معطّل'}</b>\n"
        f"• اختبار التحقق البشري: <b>{'🟢 مفعّل' if cap == '1' else '🔵 معطّل'}</b>\n"
        f"• وضع الصيانة: <b>{'🔧 مفعّل' if maint == '1' else '🟢 متاح'}</b>"
    )
    b = InlineKeyboardBuilder()
    b.row(
        colored_btn("🔁 تبديل الاشتراك الإجباري", style="primary", callback_data="adm:tog_set:global_force_sub"),
        colored_btn("🔁 تبديل التحقق البشري", style="primary", callback_data="adm:tog_set:global_captcha"),
    )
    b.row(colored_btn("🔵 رجوع للوحة التحكم", style="primary", callback_data="adm:home"))
    await cb.message.edit_text(txt, reply_markup=b.as_markup(), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("adm:tog_set:"))
async def adm_tog_setting(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb) or not cb.from_user:
        return
    key = (cb.data or "").split(":")[-1]
    if key == "global_force_sub":
        await db.set_setting("global_force_sub", "1")
        await db.log_admin(cb.from_user.id, "toggle_setting", "settings", key, "الاشتراك الإجباري العام مفعّل دائماً")
        await cb.answer("الاشتراك الإجباري العام مفعّل دائماً لحماية البوت.", show_alert=True)
        await adm_settings_menu(cb)
        return

    cur = await db.get_setting(key, "1")
    nxt = "0" if cur == "1" else "1"
    await db.set_setting(key, nxt)
    await db.log_admin(cb.from_user.id, "toggle_setting", "settings", key, f"القيمة={nxt}")
    await cb.answer("تم تحديث الإعداد.")
    await adm_settings_menu(cb)


@router.callback_query(F.data == "adm:logs")
async def adm_logs_menu(cb: CallbackQuery) -> None:
    if not await require_bot_admin(cb) or not cb.message:
        return
    logs = await db.fetch_all("SELECT * FROM admin_logs ORDER BY id DESC LIMIT 18")
    lines = ["📜 <b>سجل العمليات الإدارية:</b>\n"]
    for l in logs:
        lines.append(f"• <code>{l['actor_id']}</code> | <b>{e(l['action'])}</b> | {e(l['details'] or '')}")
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
        await cb.answer("⛔ البث مخصص للمالك الأساسي فقط.", show_alert=True)
        return
    await state.set_state(AdminActionStates.broadcast_msg)
    await cb.message.answer("📣 أرسل <b>الرسالة</b> المراد بثها لجميع مستخدمي البوت:", parse_mode=ParseMode.HTML)
    await cb.answer()


@router.message(AdminActionStates.broadcast_msg)
async def adm_broadcast_send(msg: Message, state: FSMContext, bot: Bot) -> None:
    if not msg.from_user or msg.from_user.id != OWNER_ID:
        await state.clear()
        return
    text_body = (msg.text or msg.caption or "").strip()
    if not text_body:
        await msg.answer("⚠️ أرسل نصاً صالحاً للبث.")
        return
    await state.clear()

    users = await db.fetch_all("SELECT user_id FROM users WHERE is_banned = 0")
    sent_ok = 0
    sent_fail = 0
    await msg.answer(f"⏳ جاري بث الرسالة إلى <b>{len(users)}</b> مستخدم...", parse_mode=ParseMode.HTML)

    for u in users:
        uid = int(u["user_id"])
        try:
            await bot.send_message(chat_id=uid, text=text_body, parse_mode=ParseMode.HTML)
            sent_ok += 1
            await asyncio.sleep(0.05)
        except TelegramRetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.5)
            try:
                await bot.send_message(chat_id=uid, text=text_body, parse_mode=ParseMode.HTML)
                sent_ok += 1
            except Exception:
                sent_fail += 1
        except Exception:
            sent_fail += 1

    await db.log_admin(msg.from_user.id, "broadcast", "system", "users", f"نجح={sent_ok}, فشل={sent_fail}")
    await msg.answer(
        f"🟢 <b>اكتمل البث الجماعي</b>\n• تم الإرسال بنجاح: <b>{sent_ok}</b>\n• تعذر الإرسال: <b>{sent_fail}</b>",
        parse_mode=ParseMode.HTML,
    )


# ==============================================================================
# أوامر نصية سريعة مساعدة للمالك والمشرفين
# ==============================================================================
@router.message(Command("panel"))
async def cmd_panel(msg: Message, state: FSMContext) -> None:
    await open_admin_panel_msg(msg, state)


@router.message(Command("stats"))
async def cmd_stats(msg: Message, bot: Bot) -> None:
    await menu_public_stats(msg, bot)


# ==============================================================================
# نقطة تشغيل البوت الرئيسية مع إقلاع وإغلاق نظيف ودعم Polling + Webhook
# ==============================================================================
async def main() -> None:
    global post_batcher, scheduler

    if not BOT_TOKEN or "YOUR_BOT_TOKEN" in BOT_TOKEN:
        raise RuntimeError("يرجى ضبط BOT_TOKEN قبل تشغيل البوت.")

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

    try:
        webhook_url = (os.getenv("WEBHOOK_URL") or "").strip()
        if webhook_url:
            webhook_path = os.getenv("WEBHOOK_PATH") or "/webhook"
            listen_host = os.getenv("HOST") or "0.0.0.0"
            listen_port = int(os.getenv("PORT") or "8000")
            from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
            from aiohttp import web

            full_url = f"{webhook_url.rstrip('/')}{webhook_path}"
            await bot.set_webhook(url=full_url, drop_pending_updates=False)
            app = web.Application()
            SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path=webhook_path)
            setup_application(app, dp, bot=bot)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, host=listen_host, port=listen_port)
            await site.start()
            logger.info("NOVA ROULETTE running via Webhook at %s:%s%s", listen_host, listen_port, webhook_path)
            while True:
                await asyncio.sleep(3600)
        else:
            logger.info("NOVA ROULETTE running via Long Polling...")
            await dp.start_polling(
                bot,
                allowed_updates=["message", "callback_query", "chat_member", "my_chat_member"],
            )
    finally:
        logger.info("Shutting down NOVA ROULETTE cleanly...")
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
