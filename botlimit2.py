import os
import re
import sqlite3
from datetime import datetime, timezone
from typing import Optional, List

from telegram import Update, Chat
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# =========================
# НАСТРОЙКИ
# =========================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

ADMIN_IDS = {123456789}          # Telegram ID админов
ADMIN_USERNAMES = {"",""}      # username админов без @

DB_PATH = "limits_bot.sqlite3"
CURRENCY = "₽"

RESET_CONFIRM_TTL_SECONDS = 60   # секунд на подтверждение сброса


# =========================
# БАЗА ДАННЫХ
# =========================

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn

def init_db():
    with db() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS user_limits (
            chat_id INTEGER,
            user_id INTEGER,
            limit_amount REAL,
            PRIMARY KEY (chat_id, user_id)
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS weekly_spend (
            chat_id INTEGER,
            user_id INTEGER,
            week_key TEXT,
            spend_amount REAL DEFAULT 0,
            PRIMARY KEY (chat_id, user_id, week_key)
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_usernames (
            chat_id INTEGER,
            username TEXT,
            user_id INTEGER,
            last_seen_at TEXT,
            PRIMARY KEY (chat_id, username)
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER,
            user_id INTEGER,
            week_key TEXT,
            day_key TEXT,
            delta_amount REAL,
            created_at TEXT
        )
        """)


# =========================
# ВСПОМОГАТЕЛЬНОЕ
# =========================

def now_utc():
    return datetime.now(timezone.utc)

def week_key_now():
    iso = now_utc().isocalendar()
    return f"{iso.year}-W{iso.week:02d}"

def day_key_now():
    return now_utc().date().isoformat()

def is_group(chat: Chat):
    return chat.type in ("group", "supergroup")

def is_admin(update: Update):
    u = update.effective_user
    if not u:
        return False
    if u.id in ADMIN_IDS:
        return True
    if u.username and u.username.lower() in ADMIN_USERNAMES:
        return True
    return False

def fmt_money(x: float):
    return f"{x:,.2f} {CURRENCY}".replace(",", " ")

def normalize_username(u: str):
    return u.lstrip("@").lower()

def parse_signed_amount(text: str) -> Optional[float]:
    """
    +100 / -100 / + 100 / - 100 / +100,50
    """
    m = re.fullmatch(r"([+-])\s*([\d]+(?:[.,]\d+)?)", text.strip())
    if not m:
        return None
    val = float(m.group(2).replace(",", "."))
    return val if m.group(1) == "+" else -val


# =========================
# DB ОПЕРАЦИИ
# =========================

def remember_username(chat_id, user):
    if not user.username:
        return
    with db() as conn:
        conn.execute("""
        INSERT INTO chat_usernames VALUES (?, ?, ?, ?)
        ON CONFLICT(chat_id, username)
        DO UPDATE SET user_id=?, last_seen_at=?
        """, (
            chat_id,
            normalize_username(user.username),
            user.id,
            now_utc().isoformat(),
            user.id,
            now_utc().isoformat()
        ))

def resolve_username(chat_id, username):
    with db() as conn:
        cur = conn.execute("""
        SELECT user_id FROM chat_usernames
        WHERE chat_id=? AND username=?
        """, (chat_id, normalize_username(username)))
        row = cur.fetchone()
        return row[0] if row else None


# =========================
# КОМАНДЫ
# =========================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Бот учёта трат (ПН–ВС)\n\n"
        "+100 — добавить\n"
        "-100 — исправить\n\n"
        "Команды:\n"
        "/stats — твоя статистика\n\n"
        "Админ:\n"
        "/setlimit\n"
        "/groupstats\n"
        "/resetall"
    )

async def cmd_setlimit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    msg = update.message
    chat_id = update.effective_chat.id

    # reply
    if msg.reply_to_message:
        user = msg.reply_to_message.from_user
        amount = float(context.args[0])
        with db() as conn:
            conn.execute("""
            INSERT OR REPLACE INTO user_limits VALUES (?, ?, ?)
            """, (chat_id, user.id, amount))
        await msg.reply_text(f"Лимит для @{user.username} = {fmt_money(amount)}")
        return

    # @username
    username = context.args[0]
    amount = float(context.args[1])
    uid = resolve_username(chat_id, username)
    if not uid:
        await msg.reply_text("Пользователь не найден")
        return
    with db() as conn:
        conn.execute("""
        INSERT OR REPLACE INTO user_limits VALUES (?, ?, ?)
        """, (chat_id, uid, amount))
    await msg.reply_text(f"Лимит для @{normalize_username(username)} = {fmt_money(amount)}")


async def cmd_groupstats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return

    chat_id = update.effective_chat.id
    wk = week_key_now()

    with db() as conn:
        cur = conn.execute("""
        SELECT day_key, SUM(delta_amount)
        FROM transactions
        WHERE chat_id=? AND week_key=?
        GROUP BY day_key
        ORDER BY day_key
        """, (chat_id, wk))
        days = cur.fetchall()

        cur = conn.execute("""
        SELECT ws.user_id,
               (SELECT username FROM chat_usernames
                WHERE user_id=ws.user_id AND chat_id=ws.chat_id
                ORDER BY last_seen_at DESC LIMIT 1),
               ws.spend_amount
        FROM weekly_spend ws
        WHERE ws.chat_id=? AND ws.week_key=?
        ORDER BY ws.spend_amount DESC
        """, (chat_id, wk))
        users = cur.fetchall()

    lines = ["📊 Общая статистика\n"]

    lines.append("📅 По дням:")
    for d, s in days:
        lines.append(f"{d}: {fmt_money(s)}")

    lines.append("\n👥 По участникам:")
    for uid, uname, spent in users:
        label = f"@{uname}" if uname else str(uid)
        lines.append(f"{label}: {fmt_money(spent)}")

    await update.message.reply_text("\n".join(lines))


# =========================
# +СУММА / -СУММА
# =========================

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_group(update.effective_chat):
        return

    msg = update.message
    delta = parse_signed_amount(msg.text)
    if delta is None:
        return

    chat_id = update.effective_chat.id
    user = update.effective_user
    remember_username(chat_id, user)

    wk = week_key_now()
    day = day_key_now()

    with db() as conn:
        conn.execute("""
        INSERT OR IGNORE INTO weekly_spend VALUES (?, ?, ?, 0)
        """, (chat_id, user.id, wk))

        cur = conn.execute("""
        SELECT spend_amount FROM weekly_spend
        WHERE chat_id=? AND user_id=? AND week_key=?
        """, (chat_id, user.id, wk))
        current = cur.fetchone()[0]
        new_val = max(0, current + delta)

        conn.execute("""
        UPDATE weekly_spend SET spend_amount=?
        WHERE chat_id=? AND user_id=? AND week_key=?
        """, (new_val, chat_id, user.id, wk))

        conn.execute("""
        INSERT INTO transactions VALUES (NULL, ?, ?, ?, ?, ?, ?)
        """, (chat_id, user.id, wk, day, new_val - current, now_utc().isoformat()))

    await msg.reply_text(
        f"Обновлено.\nИтого за неделю: {fmt_money(new_val)}"
    )


# =========================
# ЗАПУСК
# =========================

def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN")

    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("setlimit", cmd_setlimit))
    app.add_handler(CommandHandler("groupstats", cmd_groupstats))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    app.run_polling()

if __name__ == "__main__":
    main()
