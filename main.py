"""
Navbat/bron boti: bekor qilingan bo'sh vaqtni avtomatik qayta sotish.
FastAPI + Aiogram 3 + SQLite

Rollar:
  - Admin: faqat ADMIN_PHONE raqami bilan tasdiqlangan foydalanuvchi.
  - Xizmat ko'rsatuvchi (shifokor, sartarosh, avtomexanik...): vaqt qo'shadi, jadvalini ko'radi.
  - Mijoz: mutaxassisni tanlaydi, vaqtni band qiladi, bronni bekor qiladi.

Bron bekor qilinsa, bo'sh vaqt obunachi mijozlarga e'lon qilinadi va birinchi
tasdiqlagan mijozga beriladi. Tiklangan daromad hisoblanadi.

Ishga tushirish:
    python main.py
"""
from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import os
import re
import sqlite3
import sys
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonWebApp,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    WebAppInfo,
)
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse

from webapp import make_router

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("booking-bot")

# ----------------------------------------------------------------------------
# Sozlamalar
# ----------------------------------------------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_PHONE = os.getenv("ADMIN_PHONE", "+998978820788")  # admin shu raqam bilan tasdiqlanadi
DB_PATH = os.getenv("DB_PATH", "bot.db")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
WEBAPP_URL = (os.getenv("WEBAPP_URL") or WEBHOOK_URL).rstrip("/")  # https manzil
WEBHOOK_PATH = "/webhook"

TZ = timezone(timedelta(hours=5))  # O'zbekiston vaqti (UTC+5)
UZ_DAYS = ["Dush", "Sesh", "Chor", "Pay", "Jum", "Shan", "Yak"]


def normalize_phone(phone: str) -> str:
    """'+998 97 882-07-88' -> '998978820788'"""
    return re.sub(r"\D", "", phone or "")


ADMIN_PHONE_DIGITS = normalize_phone(ADMIN_PHONE)


# ----------------------------------------------------------------------------
# Yordamchi funksiyalar
# ----------------------------------------------------------------------------
def now_str() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def now_min() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M")


def fmt_slot(start_at: str) -> str:
    dt = datetime.strptime(start_at, "%Y-%m-%d %H:%M")
    return f"{dt:%d.%m} {UZ_DAYS[dt.weekday()]} {dt:%H:%M}"


def fmt_money(amount: int | None) -> str:
    return f"{int(amount or 0):,}".replace(",", " ") + " so'm"


def esc(text: str | None) -> str:
    return html.escape(text) if text else "—"


def uname(row) -> str:
    return f"@{html.escape(row['username'])}" if row["username"] else "—"


async def run(fn, *args):
    """Sinxron DB funksiyalarini event loop'ni bloklamasdan ishga tushiradi."""
    return await asyncio.to_thread(fn, *args)


# ----------------------------------------------------------------------------
# Ma'lumotlar bazasi (SQLite)
# ----------------------------------------------------------------------------
@contextlib.contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        first = not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'approved'").fetchone()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id       INTEGER PRIMARY KEY,
                username      TEXT,
                first_name    TEXT,
                registered_at TEXT NOT NULL,
                last_active   TEXT NOT NULL,
                start_count   INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS user_phones (
                user_id  INTEGER PRIMARY KEY,
                phone    TEXT NOT NULL,
                saved_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS roles (
                user_id INTEGER PRIMARY KEY,
                role    TEXT NOT NULL            -- 'client' yoki 'provider'
            );
            CREATE TABLE IF NOT EXISTS providers (
                user_id    INTEGER PRIMARY KEY,
                profession TEXT NOT NULL,
                price      INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS slots (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_id INTEGER NOT NULL,
                start_at    TEXT NOT NULL,       -- 'YYYY-MM-DD HH:MM'
                price       INTEGER NOT NULL,
                status      TEXT NOT NULL DEFAULT 'open',   -- 'open' | 'booked'
                client_id   INTEGER,
                booked_at   TEXT,
                UNIQUE (provider_id, start_at)
            );
            CREATE TABLE IF NOT EXISTS cancellations (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                slot_id      INTEGER NOT NULL,
                client_id    INTEGER NOT NULL,
                cancelled_at TEXT NOT NULL,
                amount       INTEGER NOT NULL,
                refilled_at  TEXT,
                refilled_by  INTEGER
            );
            CREATE TABLE IF NOT EXISTS subscriptions (
                user_id     INTEGER NOT NULL,
                provider_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, provider_id)
            );
            CREATE TABLE IF NOT EXISTS offers (
                slot_id    INTEGER NOT NULL,
                chat_id    INTEGER NOT NULL,
                message_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS blocked_users (
                user_id    INTEGER PRIMARY KEY,
                blocked_at TEXT NOT NULL
            );
            """
        )
        conn.execute("CREATE TABLE IF NOT EXISTS approved (user_id INTEGER PRIMARY KEY)")
        if "confirmed" not in [r["name"] for r in conn.execute("PRAGMA table_info(slots)")]:
            conn.execute("ALTER TABLE slots ADD COLUMN confirmed INTEGER NOT NULL DEFAULT 0")
        if first:
            conn.execute("INSERT OR IGNORE INTO approved SELECT user_id FROM providers")


# ---- foydalanuvchilar, faollik ----------------------------------------------
def is_approved(user_id: int) -> bool:
    with db() as conn:
        return conn.execute("SELECT 1 FROM approved WHERE user_id = ?", (user_id,)).fetchone() is not None


def set_approved(user_id: int, on: bool) -> None:
    with db() as conn:
        sql = "INSERT OR IGNORE INTO approved (user_id) VALUES (?)" if on else "DELETE FROM approved WHERE user_id = ?"
        conn.execute(sql, (user_id,))


def register_user(user_id: int, username: str | None, first_name: str | None) -> bool:
    """Yangi bo'lsa True, avval ro'yxatdan o'tgan bo'lsa False qaytaradi."""
    now = now_str()
    with db() as conn:
        row = conn.execute("SELECT 1 FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO users (user_id, username, first_name, registered_at, last_active, start_count) "
                "VALUES (?, ?, ?, ?, ?, 1)",
                (user_id, username, first_name, now, now),
            )
            return True
        conn.execute(
            "UPDATE users SET username = ?, first_name = ?, last_active = ?, "
            "start_count = start_count + 1 WHERE user_id = ?",
            (username, first_name, now, user_id),
        )
        return False


def touch_activity(user_id: int) -> None:
    with db() as conn:
        conn.execute("UPDATE users SET last_active = ? WHERE user_id = ?", (now_str(), user_id))
        conn.execute("DELETE FROM blocked_users WHERE user_id = ?", (user_id,))


def get_user(user_id: int) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()


def mark_blocked(user_id: int) -> None:
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO blocked_users (user_id, blocked_at) VALUES (?, ?)",
            (user_id, now_str()),
        )


def save_phone(user_id: int, phone: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO user_phones (user_id, phone, saved_at) VALUES (?, ?, ?)",
            (user_id, phone, now_str()),
        )


def get_phone(user_id: int) -> str | None:
    with db() as conn:
        row = conn.execute("SELECT phone FROM user_phones WHERE user_id = ?", (user_id,)).fetchone()
    return row["phone"] if row else None


def is_admin_user(user_id: int) -> bool:
    """Admin = tasdiqlangan telefon raqami ADMIN_PHONE ga teng bo'lgan foydalanuvchi."""
    return bool(ADMIN_PHONE_DIGITS) and get_phone(user_id) == ADMIN_PHONE_DIGITS


# ---- rollar, mutaxassislar ----------------------------------------------------
def get_role(user_id: int) -> str | None:
    if is_admin_user(user_id):
        return "admin"
    with db() as conn:
        row = conn.execute("SELECT role FROM roles WHERE user_id = ?", (user_id,)).fetchone()
    return row["role"] if row else None


def set_role(user_id: int, role: str) -> None:
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO roles (user_id, role) VALUES (?, ?)", (user_id, role))


def save_provider(user_id: int, profession: str, price: int) -> None:
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO providers (user_id, profession, price, created_at) VALUES (?, ?, ?, ?)",
            (user_id, profession, price, now_str()),
        )
        conn.execute("INSERT OR REPLACE INTO roles (user_id, role) VALUES (?, 'provider')", (user_id,))


def get_provider(user_id: int) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute(
            "SELECT p.*, u.first_name, u.username FROM providers p "
            "JOIN users u ON u.user_id = p.user_id WHERE p.user_id = ?",
            (user_id,),
        ).fetchone()


def list_providers(limit: int = 30) -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT p.*, u.first_name, "
            "(SELECT COUNT(*) FROM slots s WHERE s.provider_id = p.user_id "
            " AND s.status = 'open' AND s.start_at >= ?) AS open_count "
            "FROM providers p JOIN users u ON u.user_id = p.user_id "
            "WHERE p.user_id IN (SELECT user_id FROM approved) "
            "ORDER BY open_count DESC, p.profession LIMIT ?",
            (now_min(), limit),
        ).fetchall()


def provider_overview(limit: int = 30) -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT p.*, u.first_name, u.username, ph.phone, "
            "EXISTS (SELECT 1 FROM approved a WHERE a.user_id = p.user_id) AS approved, "
            "(SELECT COUNT(*) FROM slots s WHERE s.provider_id = p.user_id AND s.status != 'removed') AS total_slots, "
            "(SELECT COUNT(*) FROM slots s WHERE s.provider_id = p.user_id AND s.status = 'booked') AS booked_slots "
            "FROM providers p JOIN users u ON u.user_id = p.user_id "
            "LEFT JOIN user_phones ph ON ph.user_id = p.user_id "
            "ORDER BY approved, p.created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()


# ---- vaqtlar (slotlar) --------------------------------------------------------
def create_slots(provider_id: int, price: int, starts: list[str]) -> tuple[int, int]:
    added = 0
    with db() as conn:
        for start_at in starts:
            cur = conn.execute(
                "INSERT INTO slots (provider_id, start_at, price) VALUES (?, ?, ?) "
                "ON CONFLICT(provider_id, start_at) DO UPDATE SET status = 'open', price = excluded.price "
                "WHERE slots.status = 'removed'",
                (provider_id, start_at, price),
            )
            added += cur.rowcount
    return added, len(starts) - added


def get_open_slots(provider_id: int, limit: int = 20) -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT * FROM slots WHERE provider_id = ? AND status = 'open' AND start_at >= ? "
            "ORDER BY start_at LIMIT ?",
            (provider_id, now_min(), limit),
        ).fetchall()


def get_slot(slot_id: int) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute(
            "SELECT s.*, p.profession, u.first_name AS provider_name FROM slots s "
            "JOIN providers p ON p.user_id = s.provider_id "
            "JOIN users u ON u.user_id = s.provider_id WHERE s.id = ?",
            (slot_id,),
        ).fetchone()


def book_slot(slot_id: int, client_id: int) -> dict:
    """Birinchi tasdiqlagan mijozga joy beriladi: UPDATE ... WHERE status='open' atomik."""
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        slot = conn.execute("SELECT * FROM slots WHERE id = ?", (slot_id,)).fetchone()
        if slot is None:
            return {"ok": False, "reason": "missing"}
        if slot["start_at"] < now_min():
            return {"ok": False, "reason": "past"}
        if not conn.execute("SELECT 1 FROM approved WHERE user_id = ?", (slot["provider_id"],)).fetchone():
            return {"ok": False, "reason": "inactive"}
        clash = conn.execute(
            "SELECT 1 FROM slots WHERE client_id = ? AND status = 'booked' AND start_at = ?",
            (client_id, slot["start_at"]),
        ).fetchone()
        if clash:
            return {"ok": False, "reason": "conflict"}
        cur = conn.execute(
            "UPDATE slots SET status = 'booked', confirmed = 0, client_id = ?, booked_at = ? "
            "WHERE id = ? AND status = 'open'",
            (client_id, now_str(), slot_id),
        )
        if cur.rowcount == 0:
            return {"ok": False, "reason": "taken"}
        # Agar bu vaqt avval bekor qilingan bo'lsa, daromad tiklangan hisoblanadi
        refill = conn.execute(
            "UPDATE cancellations SET refilled_at = ?, refilled_by = ? WHERE id = ("
            " SELECT id FROM cancellations WHERE slot_id = ? AND refilled_at IS NULL "
            " ORDER BY id DESC LIMIT 1)",
            (now_str(), client_id, slot_id),
        )
        conn.execute(
            "INSERT OR IGNORE INTO subscriptions (user_id, provider_id) VALUES (?, ?)",
            (client_id, slot["provider_id"]),
        )
    return {"ok": True, "refilled": refill.rowcount == 1}


def cancel_booking(slot_id: int, client_id: int) -> bool:
    with db() as conn:
        slot = conn.execute("SELECT * FROM slots WHERE id = ?", (slot_id,)).fetchone()
        if slot is None:
            return False
        cur = conn.execute(
            "UPDATE slots SET status = 'open', client_id = NULL, booked_at = NULL "
            "WHERE id = ? AND client_id = ? AND status = 'booked' AND start_at >= ?",
            (slot_id, client_id, now_min()),
        )
        if cur.rowcount == 0:
            return False
        conn.execute(
            "INSERT INTO cancellations (slot_id, client_id, cancelled_at, amount) VALUES (?, ?, ?, ?)",
            (slot_id, client_id, now_str(), slot["price"]),
        )
    return True


def confirm_booking(slot_id: int, provider_id: int, client_id: int) -> bool:
    with db() as conn:
        return conn.execute(
            "UPDATE slots SET confirmed = 1 WHERE id = ? AND provider_id = ? AND client_id = ? "
            "AND status = 'booked' AND confirmed = 0 AND start_at >= ?",
            (slot_id, provider_id, client_id, now_min()),
        ).rowcount == 1


def reject_booking(slot_id: int, provider_id: int, client_id: int) -> bool:
    """Usta bronni bekor qiladi: vaqt yopiladi, qayta to'ldirilgan deb hisoblanmaydi."""
    with db() as conn:
        done = conn.execute(
            "UPDATE slots SET status = 'removed', confirmed = 0, client_id = NULL, booked_at = NULL "
            "WHERE id = ? AND provider_id = ? AND client_id = ? AND status = 'booked' AND start_at >= ?",
            (slot_id, provider_id, client_id, now_min()),
        ).rowcount == 1
        if done:
            conn.execute(
                "UPDATE cancellations SET refilled_at = NULL, refilled_by = NULL "
                "WHERE slot_id = ? AND refilled_by = ?",
                (slot_id, client_id),
            )
    return done


def find_user(who: str) -> int | None:
    """Telefon raqami (+998...) yoki Telegram ID bo'yicha foydalanuvchini topadi."""
    digits = normalize_phone(who)
    if not digits:
        return None
    phone = "998" + digits if len(digits) == 9 else digits
    with db() as conn:
        row = None
        if not who.strip().startswith("+"):
            row = conn.execute("SELECT user_id FROM users WHERE user_id = ?", (int(digits[:18]),)).fetchone()
        row = row or conn.execute("SELECT user_id FROM user_phones WHERE phone = ?", (phone,)).fetchone()
    return row["user_id"] if row else None


def get_client_bookings(client_id: int) -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT s.*, p.profession, u.first_name AS provider_name FROM slots s "
            "JOIN providers p ON p.user_id = s.provider_id "
            "JOIN users u ON u.user_id = s.provider_id "
            "WHERE s.client_id = ? AND s.status = 'booked' AND s.start_at >= ? "
            "ORDER BY s.start_at LIMIT 20",
            (client_id, now_min()),
        ).fetchall()


def get_provider_schedule(provider_id: int, limit: int = 30) -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT s.*, c.first_name AS client_name, c.username AS client_username, "
            "ph.phone AS client_phone FROM slots s "
            "LEFT JOIN users c ON c.user_id = s.client_id "
            "LEFT JOIN user_phones ph ON ph.user_id = s.client_id "
            "WHERE s.provider_id = ? AND s.status != 'removed' AND s.start_at >= ? ORDER BY s.start_at LIMIT ?",
            (provider_id, now_min(), limit),
        ).fetchall()


def delete_open_slot(slot_id: int, provider_id: int) -> bool:
    with db() as conn:
        cur = conn.execute(
            "UPDATE slots SET status = 'removed' WHERE id = ? AND provider_id = ? AND status = 'open'",
            (slot_id, provider_id),
        )
        return cur.rowcount == 1


def get_recent_bookings(limit: int = 15) -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT s.*, p.profession, pu.first_name AS provider_name, "
            "cu.first_name AS client_name, ph.phone AS client_phone FROM slots s "
            "JOIN providers p ON p.user_id = s.provider_id "
            "JOIN users pu ON pu.user_id = s.provider_id "
            "JOIN users cu ON cu.user_id = s.client_id "
            "LEFT JOIN user_phones ph ON ph.user_id = s.client_id "
            "WHERE s.status = 'booked' ORDER BY s.booked_at DESC LIMIT ?",
            (limit,),
        ).fetchall()


# ---- obunalar va e'lonlar -----------------------------------------------------
def is_subscribed(user_id: int, provider_id: int) -> bool:
    with db() as conn:
        return conn.execute(
            "SELECT 1 FROM subscriptions WHERE user_id = ? AND provider_id = ?", (user_id, provider_id)
        ).fetchone() is not None


def toggle_subscription(user_id: int, provider_id: int) -> bool:
    """Obuna bo'lsa True, bekor qilinsa False."""
    with db() as conn:
        exists = conn.execute(
            "SELECT 1 FROM subscriptions WHERE user_id = ? AND provider_id = ?", (user_id, provider_id)
        ).fetchone()
        if exists:
            conn.execute(
                "DELETE FROM subscriptions WHERE user_id = ? AND provider_id = ?", (user_id, provider_id)
            )
            return False
        conn.execute("INSERT INTO subscriptions (user_id, provider_id) VALUES (?, ?)", (user_id, provider_id))
        return True


def get_recipients(provider_id: int, exclude_user: int) -> list[int]:
    with db() as conn:
        rows = conn.execute(
            "SELECT sub.user_id FROM subscriptions sub "
            "JOIN roles r ON r.user_id = sub.user_id AND r.role = 'client' "
            "LEFT JOIN blocked_users b ON b.user_id = sub.user_id "
            "WHERE sub.provider_id = ? AND sub.user_id != ? AND b.user_id IS NULL",
            (provider_id, exclude_user),
        ).fetchall()
    return [r["user_id"] for r in rows]


def save_offer(slot_id: int, chat_id: int, message_id: int) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO offers (slot_id, chat_id, message_id) VALUES (?, ?, ?)", (slot_id, chat_id, message_id)
        )


def get_offers(slot_id: int) -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute("SELECT * FROM offers WHERE slot_id = ?", (slot_id,)).fetchall()


def clear_offers(slot_id: int) -> None:
    with db() as conn:
        conn.execute("DELETE FROM offers WHERE slot_id = ?", (slot_id,))


# ---- daromad statistikasi -----------------------------------------------------
def revenue_stats(provider_id: int | None = None) -> dict:
    """Bekor qilingan vaqtlar bo'yicha: to'ldirilgan, kutilayotgan va yo'qotilgan daromad."""
    sql = (
        "SELECT c.amount, c.refilled_at, s.start_at, s.status FROM cancellations c "
        "JOIN slots s ON s.id = c.slot_id"
    )
    params: tuple = ()
    if provider_id is not None:
        sql += " WHERE s.provider_id = ?"
        params = (provider_id,)
    now = now_min()
    res = {
        "cancelled": 0, "cancelled_sum": 0,
        "refilled": 0, "refilled_sum": 0,
        "pending": 0, "pending_sum": 0,
        "lost": 0, "lost_sum": 0,
    }
    with db() as conn:
        for r in conn.execute(sql, params).fetchall():
            res["cancelled"] += 1
            res["cancelled_sum"] += r["amount"]
            if r["refilled_at"]:
                res["refilled"] += 1
                res["refilled_sum"] += r["amount"]
            elif r["start_at"] >= now and r["status"] != "removed":
                res["pending"] += 1
                res["pending_sum"] += r["amount"]
            else:
                res["lost"] += 1
                res["lost_sum"] += r["amount"]
    res["rate"] = round(res["refilled"] * 100 / res["cancelled"]) if res["cancelled"] else 0
    return res


def provider_counts(provider_id: int) -> dict:
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM slots WHERE provider_id = ? AND status != 'removed'", (provider_id,)).fetchone()[0]
        booked = conn.execute(
            "SELECT COUNT(*) FROM slots WHERE provider_id = ? AND status = 'booked'", (provider_id,)
        ).fetchone()[0]
        income = conn.execute(
            "SELECT COALESCE(SUM(price), 0) FROM slots WHERE provider_id = ? AND status = 'booked'",
            (provider_id,),
        ).fetchone()[0]
    return {"total": total, "booked": booked, "income": income}


# ----------------------------------------------------------------------------
# Vaqt kiritishni tahlil qilish: "15.12 10:00 11:30"
# ----------------------------------------------------------------------------
DATE_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?$")
TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def parse_slots(text: str) -> tuple[list[str], list[str]]:
    now = datetime.now(TZ).replace(tzinfo=None)
    starts: list[str] = []
    errors: list[str] = []
    for line in text.splitlines():
        tokens = [t for t in re.split(r"[\s,;]+", line.strip()) if t]
        if not tokens:
            continue
        m = DATE_RE.match(tokens[0])
        if not m:
            errors.append(f"«{line.strip()}» — sana noto'g'ri")
            continue
        try:
            year = int(m[3]) if m[3] else now.year
            day = date(year, int(m[2]), int(m[1]))
            if not m[3] and day < now.date():
                day = date(year + 1, int(m[2]), int(m[1]))
        except ValueError:
            errors.append(f"«{tokens[0]}» — bunday sana yo'q")
            continue
        if len(tokens) == 1:
            errors.append(f"«{tokens[0]}» — vaqt yozilmagan")
            continue
        for t in tokens[1:]:
            tm = TIME_RE.match(t)
            if not tm or int(tm[1]) > 23 or int(tm[2]) > 59:
                errors.append(f"«{t}» — vaqt noto'g'ri")
                continue
            dt = datetime(day.year, day.month, day.day, int(tm[1]), int(tm[2]))
            if dt <= now:
                errors.append(f"{day:%d.%m} {t} — o'tib ketgan vaqt")
                continue
            starts.append(dt.strftime("%Y-%m-%d %H:%M"))
    return sorted(set(starts)), errors


# ----------------------------------------------------------------------------
# Aiogram: tugmalar, holatlar, yordamchilar
# ----------------------------------------------------------------------------
router = Router()
dp = Dispatcher()

# Admin tugmalari
BTN_ADM_BOOKINGS = "📅 Bronlar"
BTN_ADM_REVENUE = "💰 Daromad"
# Mijoz tugmalari (BTN_PROVIDERS admin uchun ham "Mutaxassislar" ro'yxatini ochadi)
BTN_PROVIDERS = "🧑‍⚕️ Mutaxassislar"
BTN_MYBOOKINGS = "📋 Bronlarim"
# Xizmat ko'rsatuvchi tugmalari
BTN_ADDSLOTS = "➕ Vaqt qo'shish"
BTN_SCHEDULE = "📅 Jadvalim"
BTN_PSTATS = "💰 Statistikam"

PENDING = "⏳ Super admin ruxsatini kuting. Ruxsat berilgach, buyurtmalar sizga keladi."
DENY_TEXT = "⛔ Bu bo'lim faqat admin uchun."


class Reg(StatesGroup):
    profession = State()
    price = State()


class AddSlots(StatesGroup):
    waiting = State()


def kb(rows: list[list[str]]) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t) for t in row] for row in rows], resize_keyboard=True
    )


def admin_menu() -> ReplyKeyboardMarkup:
    return kb(
        [
            [BTN_PROVIDERS, BTN_ADM_BOOKINGS, BTN_ADM_REVENUE],
        ]
    )


def client_menu() -> ReplyKeyboardMarkup:
    return kb([[BTN_PROVIDERS, BTN_MYBOOKINGS]])


def provider_menu() -> ReplyKeyboardMarkup:
    return kb([[BTN_ADDSLOTS, BTN_SCHEDULE], [BTN_PSTATS]])


def contact_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📱 Telefon raqamni yuborish", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def ibtn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def ikb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def chunk(buttons: list[InlineKeyboardButton], size: int = 2) -> list[list[InlineKeyboardButton]]:
    return [buttons[i : i + size] for i in range(0, len(buttons), size)]


async def menu_for(user_id: int) -> ReplyKeyboardMarkup | None:
    role = await run(get_role, user_id)
    return {"admin": admin_menu, "client": client_menu, "provider": provider_menu}.get(role, lambda: None)()


async def is_admin(user_id: int) -> bool:
    return await run(is_admin_user, user_id)


async def safe_send(bot: Bot, chat_id: int, text: str, reply_markup=None) -> Message | None:
    """Xabar yuboradi. Foydalanuvchi botni bloklagan bo'lsa, Telegram xatoligi orqali qayd etiladi."""
    try:
        return await bot.send_message(chat_id, text, reply_markup=reply_markup)
    except TelegramForbiddenError as exc:
        if "blocked" in str(exc).lower():
            await run(mark_blocked, chat_id)
            log.warning("Foydalanuvchi botni bloklagan: %s", chat_id)
    except TelegramAPIError as exc:
        log.warning("Xabar yuborilmadi (%s): %s", chat_id, exc)
    return None


async def safe_edit(cb: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    if not cb.message:
        return
    try:
        await cb.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest:
        pass


class ActivityMiddleware(BaseMiddleware):
    """Foydalanuvchi har safar xabar yoki tugma bossa, last_active yangilanadi."""

    async def __call__(self, handler, event, data):
        if getattr(event, "from_user", None):
            await run(touch_activity, event.from_user.id)
        return await handler(event, data)


# ----------------------------------------------------------------------------
# Ro'yxatdan o'tish: /start -> telefon -> rol
# ----------------------------------------------------------------------------
def role_keyboard() -> InlineKeyboardMarkup:
    return ikb([[ibtn("👤 Mijoz", "role:client")], [ibtn("🧑‍⚕️ Xizmat ko'rsatuvchi (shifokor, usta...)", "role:provider")]])


@router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    u = message.from_user
    is_new = await run(register_user, u.id, u.username, u.first_name)
    name = esc(u.first_name) if u.first_name else "do'st"
    phone = await run(get_phone, u.id)
    role = await run(get_role, u.id) if phone else None

    if role == "admin":
        return await send_panel(message, f"👋 Xush kelibsiz, admin <b>{name}</b>!\n\n")
    if role in ("client", "provider"):
        extra = (
            "Biz bilan ishlashga tayyormisiz? 🤝"
            if role == "client"
            else "Jadvalingizni boshqarish uchun menyudan foydalaning 👇"
        )
        return await message.answer(
            f"🔁 Qaytganingiz bilan, <b>{name}</b>!\nSiz avval ro'yxatdan o'tgansiz. {extra}",
            reply_markup=await menu_for(u.id),
        )
    if phone:  # raqam bor, lekin rol tanlanmagan
        return await message.answer("Siz kimsiz?", reply_markup=role_keyboard())

    if is_new:
        greeting = f"👋 Salom, <b>{name}</b>!\nBotga xush kelibsiz."
    else:
        greeting = (
            f"🔁 Qaytganingiz bilan, <b>{name}</b>!"
        )
    await message.answer(
        greeting + "\n\nRo'yxatdan o'tishni yakunlash uchun pastdagi tugma orqali telefon raqamingizni yuboring 👇",
        reply_markup=contact_keyboard(),
    )


@router.message(F.contact)
async def on_contact(message: Message, state: FSMContext):
    await state.clear()
    u = message.from_user
    contact = message.contact
    # Faqat o'z raqamini yuborgan bo'lsa qabul qilinadi (boshqaning kontakti emas)
    if contact.user_id != u.id:
        return await message.answer(
            "⚠️ Iltimos, faqat o'zingizning raqamingizni pastdagi tugma orqali yuboring.",
            reply_markup=contact_keyboard(),
        )
    if not await run(get_user, u.id):
        await run(register_user, u.id, u.username, u.first_name)
    await run(save_phone, u.id, normalize_phone(contact.phone_number))

    role = await run(get_role, u.id)
    if role == "admin":
        return await send_panel(message, "✅ Admin sifatida tasdiqlandingiz!\n\n")
    if role in ("client", "provider"):
        return await message.answer("✅ Raqamingiz yangilandi.", reply_markup=await menu_for(u.id))
    await message.answer("✅ Raqamingiz qabul qilindi.", reply_markup=ReplyKeyboardRemove())
    await message.answer("Siz kimsiz?", reply_markup=role_keyboard())


@router.callback_query(F.data.startswith("role:"))
async def on_role(cb: CallbackQuery, state: FSMContext):
    u = cb.from_user
    if not await run(get_phone, u.id):
        return await cb.answer("Avval telefon raqamingizni yuboring (/start).", show_alert=True)
    if await run(get_role, u.id):
        return await cb.answer("Siz allaqachon ro'yxatdan o'tgansiz.", show_alert=True)

    if cb.data == "role:client":
        await run(set_role, u.id, "client")
        await safe_edit(cb, "✅ Muvaffaqiyatli ro'yxatdan o'tdingiz!\nBiz bilan ishlashga tayyormisiz? 🤝")
        await cb.message.answer("Kerakli mutaxassisni tanlash uchun menyudan foydalaning 👇", reply_markup=client_menu())
    else:
        await state.set_state(Reg.profession)
        await safe_edit(cb, "🧑‍⚕️ Xizmat ko'rsatuvchi sifatida ro'yxatdan o'tamiz.")
        await cb.message.answer(
            "Kasbingiz yoki xizmat turi qanday?\n(masalan: <i>Stomatolog, Sartarosh, Avtomexanik</i>)",
            reply_markup=ReplyKeyboardRemove(),
        )
    await cb.answer()


# ----------------------------------------------------------------------------
# Admin bo'limi
# ----------------------------------------------------------------------------
def revenue_text(r: dict, title: str = "💰 <b>Daromadni tiklash statistikasi</b>") -> str:
    return (
        f"{title}\n\n"
        f"❌ Bekor qilingan vaqtlar: <b>{r['cancelled']}</b> ({fmt_money(r['cancelled_sum'])})\n"
        f"✅ Qayta to'ldirilgan: <b>{r['refilled']}</b> ({fmt_money(r['refilled_sum'])})\n"
        f"⏳ Hozir e'londa (kutilmoqda): <b>{r['pending']}</b> ({fmt_money(r['pending_sum'])})\n"
        f"📉 Yo'qotilgan: <b>{r['lost']}</b> ({fmt_money(r['lost_sum'])})\n"
        f"📈 Tiklash darajasi: <b>{r['rate']}%</b>"
    )


async def send_panel(message: Message, intro: str = ""):
    r = await run(revenue_stats, None)
    await message.answer(intro + revenue_text(r), reply_markup=admin_menu())


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    await state.clear()
    if not await is_admin(message.from_user.id):
        return await message.answer(DENY_TEXT)
    await send_panel(message)


@router.message(F.text == BTN_ADM_BOOKINGS)
async def adm_bookings(message: Message, state: FSMContext):
    await state.clear()
    if not await is_admin(message.from_user.id):
        return await message.answer(DENY_TEXT)
    rows = await run(get_recent_bookings, 15)
    if not rows:
        return await message.answer("Hozircha bronlar yo'q.")
    lines = [
        f"{i}. {fmt_slot(r['start_at'])} | {esc(r['profession'])} {esc(r['provider_name'])} ← "
        f"{esc(r['client_name'])} ({'+' + r['client_phone'] if r['client_phone'] else '—'})"
        for i, r in enumerate(rows, 1)
    ]
    await message.answer("📅 <b>Oxirgi bronlar:</b>\n\n" + "\n".join(lines))


@router.message(F.text == BTN_ADM_REVENUE)
async def adm_revenue(message: Message, state: FSMContext):
    await state.clear()
    if not await is_admin(message.from_user.id):
        return await message.answer(DENY_TEXT)
    await message.answer(revenue_text(await run(revenue_stats, None)))


async def admin_providers(message: Message):
    rows = await run(provider_overview, 30)
    if not rows:
        return await message.answer("Hozircha mutaxassislar yo'q.")
    lines = [
        f"{i}. <b>{esc(r['profession'])}</b> — {esc(r['first_name'])} ({uname(r)}) | "
        f"{'+' + r['phone'] if r['phone'] else '—'} | {fmt_money(r['price'])} | "
        f"vaqtlar: {r['booked_slots']}/{r['total_slots']} band"
        for i, r in enumerate(rows, 1)
    ]
    await message.answer("🧑‍⚕️ <b>Mutaxassislar:</b>\n\n" + "\n".join(lines))


@router.message(Command("menu"))
async def cmd_menu(message: Message, state: FSMContext):
    await state.clear()
    menu = await menu_for(message.from_user.id)
    if menu is None:
        return await message.answer("Avval /start orqali ro'yxatdan o'ting.")
    await message.answer("Menyu 👇", reply_markup=menu)


# ----------------------------------------------------------------------------
# Mijoz: mutaxassis tanlash, bron qilish, bekor qilish
# ----------------------------------------------------------------------------
async def providers_view() -> tuple[str, InlineKeyboardMarkup | None]:
    rows = await run(list_providers, 30)
    if not rows:
        return "Hozircha mutaxassislar yo'q.", None
    buttons = [
        [ibtn(f"{r['profession']} · {r['first_name']} · {r['open_count']} bo'sh", f"prov:{r['user_id']}")]
        for r in rows
    ]
    return "🧑‍⚕️ <b>Mutaxassisni tanlang:</b>", ikb(buttons)


@router.message(F.text == BTN_PROVIDERS)
async def show_providers(message: Message, state: FSMContext):
    await state.clear()
    role = await run(get_role, message.from_user.id)
    if role == "admin":
        return await admin_providers(message)
    if role != "client":
        return await message.answer("Bu bo'lim mijozlar uchun.")
    text, markup = await providers_view()
    await message.answer(text, reply_markup=markup)


async def provider_page(pid: int, client_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    p = await run(get_provider, pid)
    if not p:
        return "Mutaxassis topilmadi.", None
    slots = await run(get_open_slots, pid, 20)
    subscribed = await run(is_subscribed, client_id, pid)
    text = (
        f"🧑‍⚕️ <b>{esc(p['profession'])}</b> — {esc(p['first_name'])}\n"
        f"💰 Narx: {fmt_money(p['price'])}\n\n"
    )
    text += (
        "Bo'sh vaqtni tanlang 👇"
        if slots
        else "Hozircha bo'sh vaqt yo'q. Vaqt chiqsa darhol xabar beramiz — obuna bo'ling 👇"
    )
    rows = chunk([ibtn(fmt_slot(s["start_at"]), f"book:{s['id']}") for s in slots], 2)
    sub_text = "🔕 Xabarni o'chirish" if subscribed else "🔔 Bo'sh vaqt bo'lsa xabar bering"
    rows.append([ibtn(sub_text, f"sub:{pid}")])
    rows.append([ibtn("⬅️ Orqaga", "back:providers")])
    return text, ikb(rows)


async def require_client(cb: CallbackQuery) -> bool:
    if await run(get_role, cb.from_user.id) != "client":
        await cb.answer("Bu amal faqat mijozlar uchun.", show_alert=True)
        return False
    return True


@router.callback_query(F.data == "back:providers")
async def cb_back(cb: CallbackQuery):
    if not await require_client(cb):
        return
    text, markup = await providers_view()
    await safe_edit(cb, text, markup)
    await cb.answer()


@router.callback_query(F.data.startswith("prov:"))
async def cb_provider(cb: CallbackQuery):
    if not await require_client(cb):
        return
    text, markup = await provider_page(int(cb.data.split(":")[1]), cb.from_user.id)
    await safe_edit(cb, text, markup)
    await cb.answer()


@router.callback_query(F.data.startswith("sub:"))
async def cb_subscribe(cb: CallbackQuery):
    if not await require_client(cb):
        return
    pid = int(cb.data.split(":")[1])
    now_on = await run(toggle_subscription, cb.from_user.id, pid)
    text, markup = await provider_page(pid, cb.from_user.id)
    await safe_edit(cb, text, markup)
    await cb.answer("🔔 Obuna yoqildi" if now_on else "🔕 Obuna o'chirildi")


REASONS = {
    "taken": "⛔ Afsus, bu vaqtni boshqa mijoz band qilib bo'ldi.",
    "past": "⌛ Bu vaqt o'tib ketgan.",
    "conflict": "⚠️ Sizda shu vaqtga boshqa bron bor.",
    "missing": "❌ Bu vaqt topilmadi.",
    "inactive": "⛔ Bu servis hozircha faol emas.",
}


async def close_offers(bot: Bot, slot_id: int, keep: tuple[int, int] | None, text: str) -> None:
    """Boshqa mijozlarga yuborilgan e'lon xabarlarini 'band qilindi' ga o'zgartiradi."""
    for o in await run(get_offers, slot_id):
        if keep and (o["chat_id"], o["message_id"]) == keep:
            continue
        with contextlib.suppress(TelegramAPIError):
            await bot.edit_message_text(text, chat_id=o["chat_id"], message_id=o["message_id"], reply_markup=None)
    await run(clear_offers, slot_id)


async def process_booking(cb: CallbackQuery, bot: Bot, slot_id: int, from_offer: bool) -> None:
    if not await require_client(cb):
        return
    uid = cb.from_user.id
    keep = (cb.message.chat.id, cb.message.message_id) if cb.message else None
    res = await do_book(bot, uid, slot_id, keep)
    slot = await run(get_slot, slot_id)

    if not res["ok"]:
        reason = REASONS[res["reason"]]
        await cb.answer(reason, show_alert=True)
        if from_offer:
            await safe_edit(cb, reason)
        elif slot:  # sahifani yangilaymiz
            text, markup = await provider_page(slot["provider_id"], uid)
            await safe_edit(cb, text, markup)
        return

    when = fmt_slot(slot["start_at"])
    await safe_edit(
        cb,
        "✅ <b>Bron tasdiqlandi!</b>\n\n"
        f"🧑‍⚕️ {esc(slot['profession'])} — {esc(slot['provider_name'])}\n"
        f"🕒 {when}\n💰 {fmt_money(slot['price'])}\n\n"
        "Bekor qilish kerak bo'lsa: 📋 Bronlarim",
    )
    await cb.answer("✅ Band qilindi!")


def decision_markup(slot_id: int, client_id: int) -> InlineKeyboardMarkup:
    return ikb([[ibtn("✅ Qabul qilish", f"pok:{slot_id}:{client_id}"),
                 ibtn("❌ Bekor qilish", f"pno:{slot_id}:{client_id}")]])


async def decide(bot: Bot, provider_id: int, slot_id: int, client_id: int, accept: bool) -> bool:
    slot = await run(get_slot, slot_id)
    fn = confirm_booking if accept else reject_booking
    if not slot or not await run(fn, slot_id, provider_id, client_id):
        return False
    what = "✅ <b>Broningiz qabul qilindi</b>" if accept else "❌ <b>Broningiz usta tomonidan bekor qilindi</b>"
    await safe_send(
        bot, client_id,
        f"{what}\n🧑‍⚕️ {esc(slot['profession'])} — {esc(slot['provider_name'])}\n🕒 {fmt_slot(slot['start_at'])}",
    )
    return True


@router.callback_query(F.data.startswith("pok:") | F.data.startswith("pno:"))
async def cb_decide(cb: CallbackQuery, bot: Bot):
    action, sid, client_id = cb.data.split(":")
    if await run(get_role, cb.from_user.id) != "provider" or not await run(is_approved, cb.from_user.id):
        return await cb.answer("Sizda ruxsat yo'q.", show_alert=True)
    accept = action == "pok"
    if not await decide(bot, cb.from_user.id, int(sid), int(client_id), accept):
        return await cb.answer("Bu bron o'zgargan yoki allaqachon javob berilgan.", show_alert=True)
    await cb.answer("Qabul qilindi" if accept else "Bekor qilindi")
    if cb.message and cb.message.reply_markup:
        rows = [r for r in cb.message.reply_markup.inline_keyboard
                if not any((b.callback_data or "").endswith(f":{sid}:{client_id}") for b in r)]
        with contextlib.suppress(TelegramBadRequest):
            await cb.message.edit_reply_markup(reply_markup=ikb(rows) if rows else None)


async def do_book(bot: Bot, uid: int, slot_id: int, keep: tuple[int, int] | None = None) -> dict:
    res = await run(book_slot, slot_id, uid)
    if not res["ok"]:
        return res
    slot = await run(get_slot, slot_id)
    when = fmt_slot(slot["start_at"])
    client = await run(get_user, uid)
    phone = await run(get_phone, uid)
    await safe_send(
        bot,
        slot["provider_id"],
        f"📥 <b>Yangi bron:</b> {esc(client['first_name'])} ({uname(client)}, "
        f"{'+' + phone if phone else '—'})\n🕒 {when}",
        decision_markup(slot_id, uid),
    )
    if res["refilled"]:
        await close_offers(bot, slot_id, keep, f"⛔ Bu vaqt ({when}) boshqa mijoz tomonidan band qilindi.")
        await safe_send(
            bot,
            slot["provider_id"],
            f"🎉 <b>Bekor qilingan vaqt to'ldirildi!</b>\n🕒 {when}\n"
            f"💰 {fmt_money(slot['price'])} daromad saqlab qolindi.",
        )
    return res


@router.callback_query(F.data.startswith("book:"))
async def cb_book(cb: CallbackQuery, bot: Bot):
    await process_booking(cb, bot, int(cb.data.split(":")[1]), from_offer=False)


@router.callback_query(F.data.startswith("take:"))
async def cb_take(cb: CallbackQuery, bot: Bot):
    await process_booking(cb, bot, int(cb.data.split(":")[1]), from_offer=True)


@router.message(F.text == BTN_MYBOOKINGS)
async def my_bookings(message: Message, state: FSMContext):
    await state.clear()
    if await run(get_role, message.from_user.id) != "client":
        return await message.answer("Bu bo'lim mijozlar uchun.")
    rows = await run(get_client_bookings, message.from_user.id)
    if not rows:
        return await message.answer("Sizda hozircha faol bron yo'q. 🧑‍⚕️ Mutaxassislar bo'limidan vaqt band qiling.")
    lines = [
        f"{i}. 🕒 {fmt_slot(r['start_at'])} — {esc(r['profession'])} {esc(r['provider_name'])} ({fmt_money(r['price'])})"
        for i, r in enumerate(rows, 1)
    ]
    buttons = [[ibtn(f"❌ Bekor qilish: {fmt_slot(r['start_at'])}", f"cancel:{r['id']}")] for r in rows]
    await message.answer("📋 <b>Sizning bronlaringiz:</b>\n\n" + "\n".join(lines), reply_markup=ikb(buttons))


@router.callback_query(F.data.startswith("cancel:"))
async def cb_cancel_ask(cb: CallbackQuery):
    if not await require_client(cb):
        return
    sid = int(cb.data.split(":")[1])
    slot = await run(get_slot, sid)
    if not slot or slot["client_id"] != cb.from_user.id:
        return await cb.answer("Bu bron topilmadi.", show_alert=True)
    await safe_edit(
        cb,
        f"❓ <b>{fmt_slot(slot['start_at'])}</b> dagi bronni bekor qilmoqchimisiz?\n"
        "Bo'sh vaqt boshqa mijozlarga taklif qilinadi.",
        ikb([[ibtn("✅ Ha, bekor qilish", f"cancelyes:{sid}"), ibtn("↩️ Yo'q", "cancelno")]]),
    )
    await cb.answer()


@router.callback_query(F.data == "cancelno")
async def cb_cancel_no(cb: CallbackQuery):
    await safe_edit(cb, "👍 Bron saqlab qolindi.")
    await cb.answer()


async def announce_freed_slot(bot: Bot, slot_id: int, canceller: int) -> int:
    """Bo'shagan vaqtni obunachi mijozlarga avtomatik e'lon qiladi. Yuborilganlar sonini qaytaradi."""
    slot = await run(get_slot, slot_id)
    if not slot or not await run(is_approved, slot["provider_id"]):
        return 0
    text = (
        "🔔 <b>Bo'sh vaqt chiqdi!</b>\n\n"
        f"🧑‍⚕️ {esc(slot['profession'])} — {esc(slot['provider_name'])}\n"
        f"🕒 {fmt_slot(slot['start_at'])}\n"
        f"💰 {fmt_money(slot['price'])}\n\n"
        "Birinchi tasdiqlagan mijozga joy beriladi 👇"
    )
    markup = ikb([[ibtn("✅ Band qilish", f"take:{slot_id}")]])
    sent = 0
    for uid in await run(get_recipients, slot["provider_id"], canceller):
        msg = await safe_send(bot, uid, text, markup)
        if msg:
            await run(save_offer, slot_id, uid, msg.message_id)
            sent += 1
        await asyncio.sleep(0.05)  # Telegram limitlariga hurmat
    return sent


@router.callback_query(F.data.startswith("cancelyes:"))
async def cb_cancel_yes(cb: CallbackQuery, bot: Bot):
    if not await require_client(cb):
        return
    sid = int(cb.data.split(":")[1])
    slot = await run(get_slot, sid)
    if not slot or not await run(cancel_booking, sid, cb.from_user.id):
        await safe_edit(cb, "❌ Bronni bekor qilib bo'lmadi (allaqachon bekor qilingan yoki vaqt o'tgan).")
        return await cb.answer()
    when = fmt_slot(slot["start_at"])
    await safe_edit(cb, f"✅ <b>{when}</b> dagi bron bekor qilindi.")
    await cb.answer("Bron bekor qilindi")

    await notify_cancel(bot, sid, cb.from_user.id)


async def notify_cancel(bot: Bot, sid: int, uid: int) -> None:
    slot = await run(get_slot, sid)
    when = fmt_slot(slot["start_at"])
    client = await run(get_user, uid)
    sent = await announce_freed_slot(bot, sid, uid)
    note = (
        f"Bo'sh vaqt {sent} ta mijozga e'lon qilindi."
        if sent
        else "Obunachi mijoz yo'q, vaqt ro'yxatda bo'sh deb ko'rinadi."
    )
    await safe_send(
        bot,
        slot["provider_id"],
        f"❌ <b>Bron bekor qilindi:</b> {esc(client['first_name'])}\n🕒 {when}\n📣 {note}",
    )


# ----------------------------------------------------------------------------
# Xizmat ko'rsatuvchi: vaqt qo'shish, jadval, statistika
# ----------------------------------------------------------------------------
async def provider_only(message: Message) -> sqlite3.Row | None:
    if await run(get_role, message.from_user.id) != "provider":
        await message.answer("Bu bo'lim xizmat ko'rsatuvchilar uchun.")
        return None
    if not await run(is_approved, message.from_user.id):
        await message.answer(PENDING)
        return None
    return await run(get_provider, message.from_user.id)


@router.message(F.text == BTN_ADDSLOTS)
async def add_slots_start(message: Message, state: FSMContext):
    await state.clear()
    if not await provider_only(message):
        return
    await state.set_state(AddSlots.waiting)
    await message.answer(
        "🗓 Sana va vaqtlarni shu ko'rinishda yuboring:\n\n"
        "<code>15.12 10:00 11:00 14:30</code>\n\n"
        "Bir nechta kun uchun har birini alohida qatorga yozing:\n"
        "<code>15.12 10:00 11:00\n16.12 09:30 10:30</code>"
    )


@router.message(F.text == BTN_SCHEDULE)
async def provider_schedule(message: Message, state: FSMContext):
    await state.clear()
    if not await provider_only(message):
        return
    rows = await run(get_provider_schedule, message.from_user.id, 30)
    if not rows:
        return await message.answer("Jadval bo'sh. ➕ Vaqt qo'shish orqali vaqtlar kiriting.")
    lines, del_buttons, booked_rows = [], [], []
    for r in rows:
        if r["status"] == "open":
            lines.append(f"🟢 {fmt_slot(r['start_at'])} — bo'sh")
            if len(del_buttons) < 20:
                del_buttons.append(ibtn(f"🗑 {fmt_slot(r['start_at'])}", f"del:{r['id']}"))
        else:
            phone = f"+{r['client_phone']}" if r["client_phone"] else "—"
            mark = "✅" if r["confirmed"] else "⏳"
            lines.append(f"🔴 {fmt_slot(r['start_at'])} — {esc(r['client_name'])} ({phone}) {mark}")
            row = [ibtn(f"❌ Bekor: {fmt_slot(r['start_at'])}", f"pno:{r['id']}:{r['client_id']}")]
            if not r["confirmed"]:
                row.insert(0, ibtn("✅ Qabul", f"pok:{r['id']}:{r['client_id']}"))
            booked_rows.append(row)
    await message.answer(
        "📅 <b>Jadvalingiz:</b>\n\n" + "\n".join(lines) + "\n\n🗑 — bo'sh vaqtni o'chirish",
        reply_markup=ikb(booked_rows + chunk(del_buttons, 2)) if booked_rows or del_buttons else None,
    )


@router.callback_query(F.data.startswith("del:"))
async def cb_delete_slot(cb: CallbackQuery, bot: Bot):
    if await run(get_role, cb.from_user.id) != "provider":
        return await cb.answer("Bu amal faqat xizmat ko'rsatuvchilar uchun.", show_alert=True)
    sid = int(cb.data.split(":")[1])
    slot = await run(get_slot, sid)
    if not slot or not await run(delete_open_slot, sid, cb.from_user.id):
        return await cb.answer("Bu vaqtni o'chirib bo'lmadi (band yoki mavjud emas).", show_alert=True)
    await close_offers(bot, sid, None, f"⛔ Bu vaqt ({fmt_slot(slot['start_at'])}) bekor qilindi.")
    await cb.answer("🗑 O'chirildi")
    await safe_edit(cb, f"🗑 {fmt_slot(slot['start_at'])} o'chirildi. Yangilash uchun 📅 Jadvalim ni bosing.")


@router.message(F.text == BTN_PSTATS)
async def provider_stats(message: Message, state: FSMContext):
    await state.clear()
    p = await provider_only(message)
    if not p:
        return
    c = await run(provider_counts, message.from_user.id)
    r = await run(revenue_stats, message.from_user.id)
    await message.answer(
        f"📊 <b>{esc(p['profession'])}</b> — statistikangiz\n\n"
        f"🗓 Jami vaqtlar: <b>{c['total']}</b>\n"
        f"🔴 Band: <b>{c['booked']}</b>\n"
        f"💵 Band vaqtlardan daromad: <b>{fmt_money(c['income'])}</b>\n\n"
        + revenue_text(r, "♻️ <b>Bekor qilingan vaqtlar</b>")
    )


# ---- holatlar (FSM): ular tugmalardan keyin ro'yxatga olingan, shuning uchun tugmalar ustun --------
@router.message(Reg.profession, F.text)
async def reg_profession(message: Message, state: FSMContext):
    text = message.text.strip()
    if text.startswith("/") or not 2 <= len(text) <= 40:
        return await message.answer("Iltimos, kasbingizni 2–40 ta belgi bilan yozing (masalan: Stomatolog).")
    await state.update_data(profession=text)
    await state.set_state(Reg.price)
    await message.answer("💰 Bir qabul/xizmat narxi necha so'm? (masalan: <code>150000</code>)")


@router.message(Reg.price, F.text)
async def reg_price(message: Message, state: FSMContext):
    digits = re.sub(r"\D", "", message.text)
    price = int(digits) if digits else 0
    if not 1000 <= price <= 100_000_000:
        return await message.answer("Narxni raqam bilan yozing (1 000 dan 100 000 000 gacha). Masalan: 150000")
    u = message.from_user
    data = await state.get_data()
    if await run(get_phone, u.id) and not await run(get_role, u.id):
        await run(save_provider, u.id, data["profession"], price)
    await state.clear()
    await message.answer(
        f"✅ <b>Muvaffaqiyatli ro'yxatdan o'tdingiz!</b>\n\n"
        f"Kasb: {esc(data['profession'])}\nNarx: {fmt_money(price)}\n\n"
        + PENDING,
        reply_markup=provider_menu(),
    )


@router.message(AddSlots.waiting, F.text)
async def add_slots_input(message: Message, state: FSMContext):
    p = await run(get_provider, message.from_user.id)
    if not p or not await run(is_approved, p["user_id"]):
        await state.clear()
        return
    starts, errors = parse_slots(message.text)
    if not starts:
        return await message.answer(
            "❌ Hech qanday to'g'ri vaqt topilmadi.\n"
            + ("\n".join(errors[:8]) + "\n\n" if errors else "")
            + "Namuna: <code>15.12 10:00 11:00</code>"
        )
    added, skipped = await run(create_slots, p["user_id"], p["price"], starts)
    await state.clear()
    text = f"✅ <b>{added}</b> ta vaqt qo'shildi."
    if skipped:
        text += f"\n↪️ {skipped} tasi avvaldan mavjud edi."
    if errors:
        text += "\n\n⚠️ Qabul qilinmadi:\n" + "\n".join(errors[:8])
    await message.answer(text)


# ----------------------------------------------------------------------------
# Xatoliklar: botni bloklagan foydalanuvchi Telegram xatoligi orqali qayd etiladi
# ----------------------------------------------------------------------------
@dp.errors()
async def on_error(event: ErrorEvent) -> bool:
    exc = event.exception
    if isinstance(exc, TelegramForbiddenError) and "blocked" in str(exc).lower():
        upd = event.update
        user = (upd.message and upd.message.from_user) or (upd.callback_query and upd.callback_query.from_user)
        if user:
            await run(mark_blocked, user.id)
            log.warning("Foydalanuvchi botni bloklagan: %s", user.id)
        return True
    log.exception("Kutilmagan xatolik: %s", exc)
    return True


dp.message.outer_middleware(ActivityMiddleware())
dp.callback_query.outer_middleware(ActivityMiddleware())
dp.include_router(router)


# ----------------------------------------------------------------------------
# FastAPI
# ----------------------------------------------------------------------------
def _log_polling_result(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc:
        log.error("Polling to'xtadi: %r (BOT_TOKEN to'g'riligini tekshiring)", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN topilmadi. .env faylini tekshiring.")
    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    app.state.bot = bot
    polling_task = None

    if WEBHOOK_URL:
        await bot.set_webhook(
            url=f"{WEBHOOK_URL}{WEBHOOK_PATH}",
            secret_token=WEBHOOK_SECRET or None,
            allowed_updates=dp.resolve_used_update_types(),
        )
        log.info("Webhook o'rnatildi: %s%s", WEBHOOK_URL, WEBHOOK_PATH)
    else:
        await bot.delete_webhook()
        polling_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
        polling_task.add_done_callback(_log_polling_result)
        log.info("Polling rejimi ishga tushdi")

    if WEBAPP_URL.startswith("https://"):
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Ilova", web_app=WebAppInfo(url=f"{WEBAPP_URL}/app"))
        )
    else:
        log.warning("WEBAPP_URL (https) yo'q: Telegramda Ilova tugmasi chiqmaydi")

    yield

    if polling_task:
        polling_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await polling_task
    await bot.session.close()


app = FastAPI(title="Navbat boti", lifespan=lifespan)


@app.get("/")
async def root():
    return RedirectResponse("/app")


@app.get("/app")
async def web_app():
    return FileResponse(Path(__file__).with_name("static") / "index.html")


@app.get("/health")
async def health():
    return {"ok": True}


@app.post(WEBHOOK_PATH)
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if WEBHOOK_SECRET and x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    bot: Bot = request.app.state.bot
    update = Update.model_validate(await request.json(), context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}


app.include_router(make_router(sys.modules[__name__]))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
