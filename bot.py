import os
import re
import sqlite3
import logging
import calendar

from pathlib import Path
from datetime import (
    datetime, timedelta, timezone, date, time
)
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from telegram import (
    Update,
    ReplyKeyboardMarkup,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)


# ============================================================
# 1. НАСТРОЙКИ
# ============================================================

load_dotenv()

TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
    or os.getenv("TOKEN")
)

DB_PATH = Path(os.getenv("DB_PATH", "reminders.db"))
DEFAULT_TIMEZONE = os.getenv("TIMEZONE", "Europe/Moscow")

UTC = timezone.utc

DB_PATH.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)

user_states = {}


# ============================================================
# 2. ЧАСОВЫЕ ПОЯСА
# ============================================================

def get_timezone(name):
    name = name.strip()

    if name.upper() == "UTC":
        return UTC

    match = re.fullmatch(
        r"UTC([+-])(\d{1,2})(?::?(\d{2}))?",
        name,
        re.IGNORECASE,
    )

    if match:
        sign = 1 if match.group(1) == "+" else -1
        hours = int(match.group(2))
        minutes = int(match.group(3) or 0)

        if hours > 14 or minutes > 59:
            raise ValueError("Неверный UTC")

        if hours == 14 and minutes:
            raise ValueError("Неверный UTC")

        return timezone(
            timedelta(minutes=sign * (hours * 60 + minutes))
        )

    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Неизвестный часовой пояс")


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def get_timezone_name(user_id):
    with get_db() as conn:
        row = conn.execute(
            "SELECT timezone FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()

    return row["timezone"] if row else DEFAULT_TIMEZONE


def get_user_timezone(user_id):
    try:
        return get_timezone(get_timezone_name(user_id))
    except ValueError:
        return get_timezone(DEFAULT_TIMEZONE)


def local_now(user_id):
    return datetime.now(get_user_timezone(user_id))


def to_utc(dt):
    return dt.astimezone(UTC)


def from_utc(value, user_id):
    dt = datetime.fromisoformat(value)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)

    return dt.astimezone(get_user_timezone(user_id))


# ============================================================
# 3. БАЗА ДАННЫХ И МИГРАЦИИ
# ============================================================

def ensure_column(conn, table, column, definition):
    columns = {
        row["name"]
        for row in conn.execute(
            f"PRAGMA table_info({table})"
        ).fetchall()
    }

    if column not in columns:
        conn.execute(
            f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
        )
        logger.info(
            "Добавлен столбец %s в таблицу %s",
            column,
            table,
        )


def init_db():
    with get_db() as conn:

        # Пользователи

        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                timezone TEXT NOT NULL DEFAULT 'Europe/Moscow',
                utc_offset INTEGER DEFAULT 0
            )
        """)

        # Задачи

        conn.execute("""
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                remind_at TEXT NOT NULL,
                sent INTEGER DEFAULT 0,
                completed INTEGER DEFAULT 0,
                repeat_type TEXT DEFAULT 'none',
                priority TEXT DEFAULT 'medium',
                remind_before_minutes INTEGER DEFAULT 0,
                repeat_seconds INTEGER DEFAULT 0,
                category TEXT DEFAULT 'task'
            )
        """)

        # Дни рождения

        conn.execute("""
            CREATE TABLE IF NOT EXISTS birthdays (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                month INTEGER NOT NULL,
                day INTEGER NOT NULL
            )
        """)
        # Исправление старой таблицы birthdays
        birthday_columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(birthdays)"
            ).fetchall()
        }

        if "month" not in birthday_columns:
            conn.execute(
                "ALTER TABLE birthdays ADD COLUMN month INTEGER"
            )

        if "day" not in birthday_columns:
            conn.execute(
                "ALTER TABLE birthdays ADD COLUMN day INTEGER"
            )
        # Защита от повторной отправки поздравлений.
        # Уведомления каждого года хранятся отдельно.

        conn.execute("""
            CREATE TABLE IF NOT EXISTS birthday_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                birthday_id INTEGER NOT NULL,
                year INTEGER NOT NULL,
                days_before INTEGER NOT NULL,
                UNIQUE(birthday_id, year, days_before)
            )
        """)

        # Миграция старых таблиц.

        user_columns = {
            "timezone": "TEXT DEFAULT 'Europe/Moscow'",
            "utc_offset": "INTEGER DEFAULT 0",
        }

        for column, definition in user_columns.items():
            ensure_column(
                conn,
                "users",
                column,
                definition,
            )

        reminder_columns = {
            "completed": "INTEGER DEFAULT 0",
            "repeat_type": "TEXT DEFAULT 'none'",
            "priority": "TEXT DEFAULT 'medium'",
            "remind_before_minutes": "INTEGER DEFAULT 0",
            "repeat_seconds": "INTEGER DEFAULT 0",
            "category": "TEXT DEFAULT 'task'",
        }

        for column, definition in reminder_columns.items():
            ensure_column(
                conn,
                "reminders",
                column,
                definition,
            )

        # Перенос пользователей из старой базы.

        old_users = conn.execute("""
            SELECT DISTINCT user_id, chat_id
            FROM reminders
        """).fetchall()

        for user in old_users:
            conn.execute("""
                INSERT OR IGNORE INTO users
                (user_id, chat_id, timezone, utc_offset)
                VALUES (?, ?, ?, 0)
            """, (
                user["user_id"],
                user["chat_id"],
                DEFAULT_TIMEZONE,
            ))

        # Также восстанавливаем пользователей из дней рождения.

        birthday_users = conn.execute("""
            SELECT DISTINCT user_id, chat_id
            FROM birthdays
        """).fetchall()

        for user in birthday_users:
            conn.execute("""
                INSERT OR IGNORE INTO users
                (user_id, chat_id, timezone, utc_offset)
                VALUES (?, ?, ?, 0)
            """, (
                user["user_id"],
                user["chat_id"],
                DEFAULT_TIMEZONE,
            ))

        # У старых пользователей может отсутствовать часовой пояс.

        conn.execute("""
            UPDATE users
            SET timezone = ?
            WHERE timezone IS NULL OR timezone = ''
        """, (DEFAULT_TIMEZONE,))

        conn.execute("""
            UPDATE reminders
            SET repeat_seconds = 0
            WHERE repeat_seconds IS NULL
        """)

        conn.execute("""
            UPDATE reminders
            SET category = 'task'
            WHERE category IS NULL
        """)

    logger.info("База данных проверена и обновлена.")


def register_user(user_id, chat_id):
    with get_db() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO users
            (user_id, chat_id, timezone, utc_offset)
            VALUES (?, ?, ?, 0)
        """, (
            user_id,
            chat_id,
            DEFAULT_TIMEZONE,
        ))

        conn.execute("""
            UPDATE users
            SET chat_id = ?
            WHERE user_id = ?
        """, (chat_id, user_id))


# ============================================================
# 4. ГЛАВНОЕ МЕНЮ
# ============================================================

MAIN_MENU = ReplyKeyboardMarkup(
    [
        ["➕ Добавить задачу", "📋 Мои задачи"],
        ["🎂 Дни рождения", "📅 План дня"],
        ["📊 Статистика", "⚙️ Настройки"],
        ["❓ Помощь"],
    ],
    resize_keyboard=True,
)


def back_keyboard():
    return ReplyKeyboardMarkup(
        [["⬅️ Назад"]],
        resize_keyboard=True,
    )


def repeat_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "Без повтора",
                callback_data="repeat:none",
            )
        ],
        [
            InlineKeyboardButton(
                "Каждый день",
                callback_data="repeat:daily",
            )
        ],
        [
            InlineKeyboardButton(
                "Каждую неделю",
                callback_data="repeat:weekly",
            )
        ],
        [
            InlineKeyboardButton(
                "Каждый месяц",
                callback_data="repeat:monthly",
            )
        ],
        [
            InlineKeyboardButton(
                "Свой вариант",
                callback_data="repeat:custom",
            )
        ],
    ])


def priority_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🟢 Низкий",
                callback_data="priority:low",
            )
        ],
        [
            InlineKeyboardButton(
                "🟡 Средний",
                callback_data="priority:medium",
            )
        ],
        [
            InlineKeyboardButton(
                "🔴 Высокий",
                callback_data="priority:high",
            )
        ],
    ])


def advance_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "Без предупреждения",
                callback_data="advance:0",
            )
        ],
        [
            InlineKeyboardButton(
                "За 5 минут",
                callback_data="advance:5",
            ),
            InlineKeyboardButton(
                "За 10 минут",
                callback_data="advance:10",
            ),
        ],
        [
            InlineKeyboardButton(
                "За 30 минут",
                callback_data="advance:30",
            )
        ],
    ])


def reminder_keyboard(reminder_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ Выполнено",
                callback_data=f"done:{reminder_id}",
            ),
            InlineKeyboardButton(
                "🗑 Удалить",
                callback_data=f"delete:{reminder_id}",
            ),
        ]
    ])


def birthday_keyboard(birthday_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🗑 Удалить",
                callback_data=f"birthday:del:{birthday_id}",
            )
        ]
    ])


# ============================================================
# 5. РАБОТА С ЗАДАЧАМИ
# ============================================================

def add_reminder(
    user_id,
    chat_id,
    text,
    remind_at,
    repeat_type="none",
    priority="medium",
    advance=0,
    repeat_seconds=0,
    category="task",
):
    with get_db() as conn:
        cursor = conn.execute("""
            INSERT INTO reminders (
                user_id,
                chat_id,
                text,
                remind_at,
                sent,
                completed,
                repeat_type,
                priority,
                remind_before_minutes,
                repeat_seconds,
                category
            )
            VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)
        """, (
            user_id,
            chat_id,
            text,
            to_utc(remind_at).isoformat(),
            repeat_type,
            priority,
            advance,
            repeat_seconds,
            category,
        ))

        return cursor.lastrowid


def get_reminder(reminder_id):
    with get_db() as conn:
        return conn.execute("""
            SELECT *
            FROM reminders
            WHERE id = ?
        """, (reminder_id,)).fetchone()


def get_user_reminders(user_id, category=None):
    with get_db() as conn:

        if category:
            return conn.execute("""
                SELECT *
                FROM reminders
                WHERE user_id = ?
                  AND completed = 0
                  AND category = ?
                ORDER BY remind_at
            """, (user_id, category)).fetchall()

        return conn.execute("""
            SELECT *
            FROM reminders
            WHERE user_id = ?
              AND completed = 0
            ORDER BY remind_at
        """, (user_id,)).fetchall()


def delete_reminder(reminder_id, user_id):
    with get_db() as conn:
        cursor = conn.execute("""
            DELETE FROM reminders
            WHERE id = ? AND user_id = ?
        """, (reminder_id, user_id))

        return cursor.rowcount > 0


def complete_reminder(reminder_id, user_id):
    with get_db() as conn:
        reminder = conn.execute("""
            SELECT *
            FROM reminders
            WHERE id = ?
              AND user_id = ?
              AND completed = 0
        """, (reminder_id, user_id)).fetchone()

        if not reminder:
            return None

        conn.execute("""
            UPDATE reminders
            SET completed = 1
            WHERE id = ?
        """, (reminder_id,))

        return reminder


# ============================================================
# 6. ПОВТОРЕНИЯ
# ============================================================

def add_months(dt, months):
    total = dt.year * 12 + dt.month - 1 + months

    year = total // 12
    month = total % 12 + 1

    day = min(
        dt.day,
        calendar.monthrange(year, month)[1],
    )

    return dt.replace(
        year=year,
        month=month,
        day=day,
    )


def parse_custom_interval(value):
    """
    Примеры:
    2 часа
    5 часов
    1 день
    2 недели
    3 месяца
    6 месяцев
    """

    value = value.lower().strip().replace(",", ".")

    match = re.fullmatch(
        r"(\d+)\s*(час|часа|часов|ч|день|дня|дней|д|"
        r"неделя|недели|недель|н|месяц|месяца|месяцев|м)",
        value,
    )

    if not match:
        return None

    amount = int(match.group(1))
    unit = match.group(2)

    if amount <= 0:
        return None

    if unit in ("час", "часа", "часов", "ч"):
        seconds = amount * 3600

    elif unit in ("день", "дня", "дней", "д"):
        seconds = amount * 86400

    elif unit in ("неделя", "недели", "недель", "н"):
        seconds = amount * 7 * 86400

    else:
        if amount > 6:
            return None

        seconds = amount * 30 * 86400

    if seconds < 3600 or seconds > 183 * 86400:
        return None

    return seconds


def calculate_next_date(old_date, repeat_type, user_id, repeat_seconds=0):
    tz = get_user_timezone(user_id)
    old_date = old_date.astimezone(tz)

    if repeat_type == "daily":
        next_date = old_date + timedelta(days=1)

    elif repeat_type == "weekly":
        next_date = old_date + timedelta(weeks=1)

    elif repeat_type == "monthly":
        next_date = add_months(old_date, 1)

    elif repeat_type == "custom":
        if repeat_seconds <= 0:
            return None

        next_date = old_date + timedelta(seconds=repeat_seconds)

    else:
        return None

    now = datetime.now(tz)

    attempts = 0

    while next_date <= now and attempts < 10000:
        if repeat_type == "daily":
            next_date += timedelta(days=1)

        elif repeat_type == "weekly":
            next_date += timedelta(weeks=1)

        elif repeat_type == "monthly":
            next_date = add_months(next_date, 1)

        else:
            next_date += timedelta(seconds=repeat_seconds)

        attempts += 1

    return next_date


# ============================================================
# 7. ПЛАНИРОВЩИК
# ============================================================

def remove_jobs(application, reminder_id):
    if application.job_queue is None:
        return

    for suffix in ("main", "early"):
        name = f"reminder_{suffix}_{reminder_id}"

        for job in application.job_queue.get_jobs_by_name(name):
            job.schedule_removal()


def schedule_reminder(application, reminder_id):
    reminder = get_reminder(reminder_id)

    if not reminder:
        return

    if reminder["completed"] or reminder["sent"]:
        return

    queue = application.job_queue

    if queue is None:
        logger.error("JobQueue недоступен.")
        return

    remove_jobs(application, reminder_id)

    remind_at = datetime.fromisoformat(
        reminder["remind_at"]
    )

    if remind_at.tzinfo is None:
        remind_at = remind_at.replace(tzinfo=UTC)

    remind_at = remind_at.astimezone(UTC)
    now = datetime.now(UTC)

    delay = max(
        0,
        (remind_at - now).total_seconds(),
    )

    queue.run_once(
        send_reminder,
        when=delay,
        data=reminder_id,
        name=f"reminder_main_{reminder_id}",
    )

    advance = reminder["remind_before_minutes"]

    if advance > 0:
        early_at = remind_at - timedelta(minutes=advance)

        if early_at > now:
            queue.run_once(
                send_early_reminder,
                when=(early_at - now).total_seconds(),
                data=reminder_id,
                name=f"reminder_early_{reminder_id}",
            )


async def send_early_reminder(context):
    reminder_id = context.job.data
    reminder = get_reminder(reminder_id)

    if not reminder or reminder["completed"] or reminder["sent"]:
        return

    try:
        await context.bot.send_message(
            chat_id=reminder["chat_id"],
            text=(
                "⏰ СКОРО НАПОМИНАНИЕ!\n\n"
                f"Через {reminder['remind_before_minutes']} минут:\n"
                f"📝 {reminder['text']}"
            ),
        )

    except Exception:
        logger.exception("Ошибка предварительного уведомления")


async def send_reminder(context):
    reminder_id = context.job.data
    reminder = get_reminder(reminder_id)

    if not reminder or reminder["completed"] or reminder["sent"]:
        return

    priorities = {
        "low": "🟢 Низкий",
        "medium": "🟡 Средний",
        "high": "🔴 Высокий",
    }

    try:
        if reminder["category"] == "plan":
            title = "📅 ПЛАН ДНЯ"
        else:
            title = "🔔 НАПОМИНАНИЕ"

        text = (
            f"{title}\n\n"
            f"📝 {reminder['text']}"
        )

        if reminder["category"] != "plan":
            text += (
                "\n⭐ Приоритет: "
                f"{priorities.get(reminder['priority'], 'Средний')}"
            )

        await context.bot.send_message(
            chat_id=reminder["chat_id"],
            text=text,
            reply_markup=reminder_keyboard(reminder_id),
        )

        with get_db() as conn:
            conn.execute("""
                UPDATE reminders
                SET sent = 1
                WHERE id = ?
            """, (reminder_id,))

    except Exception:
        logger.exception("Ошибка отправки напоминания")


async def restore_reminders(application):
    with get_db() as conn:
        reminders = conn.execute("""
            SELECT id
            FROM reminders
            WHERE sent = 0 AND completed = 0
        """).fetchall()

    for reminder in reminders:
        schedule_reminder(
            application,
            reminder["id"],
        )

    logger.info(
        "Восстановлено напоминаний: %s",
        len(reminders),
    )


# ============================================================
# 8. МОИ ЗАДАЧИ
# ============================================================

async def show_tasks(message, user_id):
    reminders = get_user_reminders(user_id, "task")

    if not reminders:
        await message.reply_text(
            "📭 Активных задач пока нет.",
            reply_markup=MAIN_MENU,
        )
        return

    await message.reply_text(
        f"📋 Твои активные задачи: {len(reminders)}",
        reply_markup=MAIN_MENU,
    )

    priorities = {
        "low": "🟢 Низкий",
        "medium": "🟡 Средний",
        "high": "🔴 Высокий",
    }

    repeats = {
        "none": "Без повтора",
        "daily": "Каждый день",
        "weekly": "Каждую неделю",
        "monthly": "Каждый месяц",
        "custom": "Свой интервал",
    }

    for reminder in reminders[:40]:
        dt = from_utc(reminder["remind_at"], user_id)

        repeat_name = repeats.get(
            reminder["repeat_type"],
            "Без повтора",
        )

        if reminder["repeat_type"] == "custom":
            seconds = reminder["repeat_seconds"]
            repeat_name += f" ({seconds // 3600} ч. в эквиваленте)"

        await message.reply_text(
            f"📝 {reminder['text']}\n\n"
            f"📅 {dt.strftime('%d.%m.%Y в %H:%M')}\n"
            f"⭐ {priorities.get(reminder['priority'], '🟡 Средний')}\n"
            f"🔁 Повтор: {repeat_name}\n"
            f"⏰ Статус: "
            f"{'Отправлено' if reminder['sent'] else 'Ожидает'}",
            reply_markup=reminder_keyboard(reminder["id"]),
        )


# ============================================================
# 9. СТАТИСТИКА
# ============================================================

def get_statistics(user_id):
    with get_db() as conn:
        completed = conn.execute("""
            SELECT COUNT(*) AS n
            FROM reminders
            WHERE user_id = ?
              AND completed = 1
              AND category = 'task'
        """, (user_id,)).fetchone()["n"]

        active = conn.execute("""
            SELECT COUNT(*) AS n
            FROM reminders
            WHERE user_id = ?
              AND completed = 0
              AND category = 'task'
        """, (user_id,)).fetchone()["n"]

        overdue = conn.execute("""
            SELECT COUNT(*) AS n
            FROM reminders
            WHERE user_id = ?
              AND completed = 0
              AND category = 'task'
              AND remind_at < ?
        """, (
            user_id,
            datetime.now(UTC).isoformat(),
        )).fetchone()["n"]

    return completed, active, overdue


async def show_statistics(message, user_id):
    completed, active, overdue = get_statistics(user_id)

    await message.reply_text(
        "📊 ТВОЯ СТАТИСТИКА\n\n"
        f"✅ Выполнено задач: {completed}\n"
        f"📌 Активных задач: {active}\n"
        f"⚠️ Просроченных задач: {overdue}",
        reply_markup=MAIN_MENU,
    )


# ============================================================
# 10. ДНИ РОЖДЕНИЯ
# ============================================================

def add_birthday(user_id, chat_id, name, month, day):
    with get_db() as conn:
        cursor = conn.execute("""
            INSERT INTO birthdays (
                user_id, chat_id, name, month, day
            )
            VALUES (?, ?, ?, ?, ?)
        """, (
            user_id,
            chat_id,
            name,
            month,
            day,
        ))

        return cursor.lastrowid


def get_birthdays(user_id):
    with get_db() as conn:
        return conn.execute("""
            SELECT *
            FROM birthdays
            WHERE user_id = ?
            ORDER BY month, day
        """, (user_id,)).fetchall()


def delete_birthday(birthday_id, user_id):
    with get_db() as conn:
        cursor = conn.execute("""
            DELETE FROM birthdays
            WHERE id = ? AND user_id = ?
        """, (birthday_id, user_id))

        if cursor.rowcount:
            conn.execute("""
                DELETE FROM birthday_notifications
                WHERE birthday_id = ?
            """, (birthday_id,))

        return cursor.rowcount > 0


def next_birthday(month, day, today):
    for year in (today.year, today.year + 1):
        try:
            birthday = date(year, month, day)
        except ValueError:
            continue

        if birthday >= today:
            return birthday

    return None


async def birthday_daily_check(context):
    user_id, chat_id = context.job.data

    today = local_now(user_id).date()
    birthdays = get_birthdays(user_id)

    for birthday in birthdays:
        target = next_birthday(
            birthday["month"],
            birthday["day"],
            today,
        )

        if target is None:
            continue

        days_left = (target - today).days

        if days_left not in (7, 3, 1, 0):
            continue

        year = target.year

        # Защита от повторной отправки в течение одного года.

        with get_db() as conn:
            cursor = conn.execute("""
                INSERT OR IGNORE INTO birthday_notifications (
                    birthday_id,
                    year,
                    days_before
                )
                VALUES (?, ?, ?)
            """, (
                birthday["id"],
                year,
                days_left,
            ))

            if cursor.rowcount == 0:
                continue

        if days_left == 7:
            notification = (
                "🎂 СКОРО ДЕНЬ РОЖДЕНИЯ!\n\n"
                f"Через неделю день рождения у "
                f"{birthday['name']}!"
            )

        elif days_left == 3:
            notification = (
                "🎉 УЖЕ СОВСЕМ СКОРО!\n\n"
                f"Через 3 дня день рождения у "
                f"{birthday['name']}!"
            )

        elif days_left == 1:
            notification = (
                "🎁 НЕ ЗАБУДЬ!\n\n"
                f"Завтра день рождения у "
                f"{birthday['name']}!"
            )

        else:
            notification = (
                "🎂 СЕГОДНЯ ДЕНЬ РОЖДЕНИЯ!\n\n"
                f"Сегодня день рождения у "
                f"{birthday['name']}!\n\n"
                "Не забудь поздравить!"
            )

        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=notification,
            )

        except Exception:
            # Если отправка не удалась, разрешаем повторную попытку.
            with get_db() as conn:
                conn.execute("""
                    DELETE FROM birthday_notifications
                    WHERE birthday_id = ?
                      AND year = ?
                      AND days_before = ?
                """, (
                    birthday["id"],
                    year,
                    days_left,
                ))

            logger.exception("Ошибка уведомления о дне рождения")


async def show_birthdays(message, user_id):
    birthdays = get_birthdays(user_id)

    lines = ["🎂 ТВОИ ДНИ РОЖДЕНИЯ\n"]

    keyboard = [
        [
            InlineKeyboardButton(
                "➕ Добавить день рождения",
                callback_data="birthday:add",
            )
        ]
    ]

    if not birthdays:
        lines.append("Пока нет добавленных дней рождения.")

    for birthday in birthdays[:30]:
        lines.append(
            f"🎈 {birthday['name']} — "
            f"{birthday['day']:02d}.{birthday['month']:02d}"
        )

        keyboard.append([
            InlineKeyboardButton(
                f"🗑 Удалить: {birthday['name'][:25]}",
                callback_data=f"birthday:del:{birthday['id']}",
            )
        ])

    await message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


# ============================================================
# 11. ПЛАН ДНЯ
# ============================================================

async def start_plan(message, user_id):
    user_states[user_id] = {
        "step": "plan_text",
    }

    await message.reply_text(
        "📅 СОЗДАНИЕ ПЛАНА ДНЯ\n\n"
        "Напиши первое дело, которое нужно выполнить.\n\n"
        "Например: Сделать домашнее задание.",
        reply_markup=back_keyboard(),
    )


async def show_plan(message, user_id):
    today = local_now(user_id).date()

    reminders = get_user_reminders(user_id, "plan")

    today_items = []

    for reminder in reminders:
        dt = from_utc(reminder["remind_at"], user_id)

        if dt.date() == today:
            today_items.append((reminder, dt))

    lines = [
        f"📅 ПЛАН НА {today.strftime('%d.%m.%Y')}\n"
    ]

    if not today_items:
        lines.append(
            "Пока план пуст.\n\n"
            "Добавь первое дело!"
        )

    keyboard = [
        [
            InlineKeyboardButton(
                "➕ Добавить дело",
                callback_data="plan:add",
            )
        ]
    ]

    for reminder, dt in today_items:
        lines.append(
            f"\n🕒 {dt.strftime('%H:%M')}\n"
            f"📝 {reminder['text']}"
        )

        keyboard.append([
            InlineKeyboardButton(
                f"✅ Выполнить: {reminder['text'][:20]}",
                callback_data=f"done:{reminder['id']}",
            )
        ])

        keyboard.append([
            InlineKeyboardButton(
                f"🗑 Удалить: {reminder['text'][:20]}",
                callback_data=f"delete:{reminder['id']}",
            )
        ])

    keyboard.append([
        InlineKeyboardButton(
            "⬅️ Главное меню",
            callback_data="home",
        )
    ])

    await message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


# ============================================================
# 12. ПЕРСОНАЛЬНЫЕ ЕЖЕДНЕВНЫЕ ЗАДАНИЯ
# ============================================================

def schedule_user_daily_jobs(application, user_id, chat_id):
    queue = application.job_queue

    if queue is None:
        return

    for name in (
        f"birthdays_{user_id}",
    ):
        for job in queue.get_jobs_by_name(name):
            job.schedule_removal()

    tz = get_user_timezone(user_id)

    queue.run_daily(
        birthday_daily_check,
        time=time(hour=9, minute=0, tzinfo=tz),
        data=(user_id, chat_id),
        name=f"birthdays_{user_id}",
    )


# ============================================================
# 13. НАСТРОЙКИ
# ============================================================

def settings_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🌍 Изменить часовой пояс",
                callback_data="timezone:change",
            )
        ],
        [
            InlineKeyboardButton(
                "⬅️ Главное меню",
                callback_data="home",
            )
        ],
    ])


async def show_settings(message, user_id):
    timezone_name = get_timezone_name(user_id)

    now = local_now(user_id)

    await message.reply_text(
        "⚙️ НАСТРОЙКИ\n\n"
        f"🌍 Часовой пояс: {timezone_name}\n"
        f"🕒 Текущее местное время: "
        f"{now.strftime('%d.%m.%Y %H:%M')}\n\n"
        "Все напоминания отправляются по твоему "
        "местному времени.",
        reply_markup=settings_keyboard(),
    )


async def change_timezone(update, context):
    query = update.callback_query
    user_id = query.from_user.id

    user_states[user_id] = {
        "step": "timezone",
    }

    await query.edit_message_text(
        "🌍 ИЗМЕНЕНИЕ ЧАСОВОГО ПОЯСА\n\n"
        "Напиши свой часовой пояс.\n\n"
        "Примеры:\n\n"
        "Europe/Berlin — Германия\n"
        "Asia/Yekaterinburg — Екатеринбург\n"
        "Europe/Moscow — Москва\n"
        "Asia/Tokyo — Токио\n"
        "UTC+5 — постоянное смещение\n\n"
        "Лучше использовать название города из списка "
        "IANA, чтобы летнее и зимнее время менялось автоматически."
    )


async def save_timezone(update, context, value):
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    try:
        tz = get_timezone(value)
    except ValueError:
        await update.message.reply_text(
            "❌ Не удалось распознать часовой пояс.\n\n"
            "Пример: Europe/Berlin или Asia/Yekaterinburg."
        )
        return

    with get_db() as conn:
        conn.execute("""
            UPDATE users
            SET timezone = ?
            WHERE user_id = ?
        """, (value, user_id))

        offset = datetime.now(tz).utcoffset()

        offset_minutes = int(
            offset.total_seconds() // 60
        )

        conn.execute("""
            UPDATE users
            SET utc_offset = ?
            WHERE user_id = ?
        """, (
            offset_minutes,
            user_id,
        ))

    user_states.pop(user_id, None)

    schedule_user_daily_jobs(
        context.application,
        user_id,
        chat_id,
    )

    await update.message.reply_text(
        "✅ ЧАСОВОЙ ПОЯС ИЗМЕНЁН!\n\n"
        f"🌍 {value}\n"
        f"🕒 Местное время: "
        f"{datetime.now(tz).strftime('%d.%m.%Y %H:%M')}",
        reply_markup=MAIN_MENU,
    )


# ============================================================
# 14. СОЗДАНИЕ ЗАДАЧ
# ============================================================

async def start_task(message, user_id):
    user_states[user_id] = {
        "step": "task_text",
        "category": "task",
    }

    await message.reply_text(
        "📝 Напиши название задачи.",
        reply_markup=back_keyboard(),
    )


async def start_birthday(message, user_id):
    user_states[user_id] = {
        "step": "birthday_name",
    }

    await message.reply_text(
        "🎂 Как зовут именинника?",
        reply_markup=back_keyboard(),
    )


async def start_plan_item(message, user_id):
    user_states[user_id] = {
        "step": "plan_text",
        "category": "plan",
    }

    await message.reply_text(
        "📅 Напиши название дела для плана дня.",
        reply_markup=back_keyboard(),
    )


# ============================================================
# 15. СОЗДАНИЕ НЕСКОЛЬКИХ ВРЕМЁН
# ============================================================

def parse_datetime_list(value, user_id):
    """
    Можно указать несколько дат и времён через запятую
    или с новой строки.
    """

    parts = re.split(r"[,;\n]+", value)

    result = []
    now = local_now(user_id)

    for part in parts:
        part = part.strip()

        if not part:
            continue

        dt = datetime.strptime(
            part,
            "%d.%m.%Y %H:%M",
        ).replace(tzinfo=get_user_timezone(user_id))

        if dt <= now:
            raise ValueError("Дата должна быть в будущем.")

        result.append(dt)

    if not result:
        raise ValueError("Не указано ни одного времени.")

    if len(result) > 20:
        raise ValueError("Можно указать максимум 20 времён.")

    return result


# ============================================================
# 16. ПОМОЩЬ
# ============================================================

async def show_help(message):
    await message.reply_text(
        "❓ ПОМОЩЬ ПО БОТУ\n\n"

        "➕ ДОБАВИТЬ ЗАДАЧУ\n"
        "Создаёт отдельное напоминание. "
        "Можно указать несколько дат и времён.\n\n"

        "📋 МОИ ЗАДАЧИ\n"
        "Показывает все активные задачи. "
        "Можно отметить их выполненными или удалить.\n\n"

        "🎂 ДНИ РОЖДЕНИЯ\n"
        "Хранит даты рождения знакомых. "
        "Напоминает за неделю, за 3 дня, за день "
        "и непосредственно в день рождения.\n\n"

        "📅 ПЛАН ДНЯ\n"
        "Позволяет собрать несколько дел в один "
        "список на текущий день.\n\n"

        "📊 СТАТИСТИКА\n"
        "Показывает количество выполненных, активных "
        "и просроченных задач.\n\n"

        "⚙️ НАСТРОЙКИ\n"
        "Позволяют менять часовой пояс. "
        "Это особенно важно, если ты живёшь в другой стране.\n\n"

        "🔁 ПОВТОРЕНИЕ\n"
        "Можно выбрать ежедневное, еженедельное, "
        "ежемесячное или собственное повторение.\n\n"

        "⏰ ПРЕДУПРЕЖДЕНИЕ\n"
        "Можно получить дополнительное сообщение "
        "за несколько минут до задачи.\n\n"

        "⬅️ НАЗАД\n"
        "Возвращает в главное меню.\n\n"

        "Все даты и времена используются "
        "с учётом установленного часового пояса.",
        reply_markup=MAIN_MENU,
    )


# ============================================================
# 17. ОБРАБОТКА ТЕКСТОВ
# ============================================================

async def handle_text(update, context):
    message = update.message

    if not message or not message.text:
        return

    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    text = message.text.strip()

    register_user(user_id, chat_id)

    # Назад

    if text == "⬅️ Назад":
        user_states.pop(user_id, None)

        await message.reply_text(
            "🏠 Главное меню.",
            reply_markup=MAIN_MENU,
        )
        return

    # Главное меню

    if text == "➕ Добавить задачу":
        await start_task(message, user_id)
        return

    if text == "📋 Мои задачи":
        user_states.pop(user_id, None)
        await show_tasks(message, user_id)
        return

    if text == "🎂 Дни рождения":
        user_states.pop(user_id, None)
        await show_birthdays(message, user_id)
        return

    if text == "📅 План дня":
        user_states.pop(user_id, None)
        await show_plan(message, user_id)
        return

    if text == "📊 Статистика":
        user_states.pop(user_id, None)
        await show_statistics(message, user_id)
        return

    if text == "⚙️ Настройки":
        user_states.pop(user_id, None)
        await show_settings(message, user_id)
        return

    if text == "❓ Помощь":
        user_states.pop(user_id, None)
        await show_help(message)
        return

    state = user_states.get(user_id)

    if not state:
        await message.reply_text(
            "Выбери действие в главном меню.",
            reply_markup=MAIN_MENU,
        )
        return

    step = state["step"]

    # Часовой пояс

    if step == "timezone":
        await save_timezone(update, context, text)
        return

    # Название задачи или дела

    if step in ("task_text", "plan_text"):
        if not text or len(text) > 500:
            await message.reply_text(
                "Название должно содержать от 1 до 500 символов."
            )
            return

        state["text"] = text

        if step == "plan_text":
            state["step"] = "plan_datetime"

            await message.reply_text(
                "🕒 Напиши дату и время дела.\n\n"
                "Формат: ДД.ММ.ГГГГ ЧЧ:ММ\n"
                "Например: 05.12.2026 15:30"
            )
            return

        state["step"] = "task_datetime"

        await message.reply_text(
            "📅 Введи дату и время напоминания.\n\n"
            "Формат: ДД.ММ.ГГГГ ЧЧ:ММ\n"
            "Например: 10.12.2026 18:30\n\n"
            "ВАЖНО: можно выбрать несколько времён.\n"
            "Для этого введи их через запятую.\n\n"
            "Например:\n"
            "10.12.2026 09:00, 10.12.2026 18:00\n\n"
            f"Твой часовой пояс: {get_timezone_name(user_id)}"
        )
        return

    # Дата и время обычной задачи

    if step == "task_datetime":
        try:
            dates = parse_datetime_list(text, user_id)

        except ValueError:
            await message.reply_text(
                "❌ Не удалось распознать дату или время.\n\n"
                "Используй формат:\n"
                "10.12.2026 18:30\n\n"
                "Несколько времён можно указать через запятую."
            )
            return

        state["dates"] = dates
        state["step"] = "task_repeat"

        await message.reply_text(
            "🔁 Как часто повторять задачу?",
            reply_markup=repeat_keyboard(),
        )
        return

    # Собственный интервал

    if step == "task_custom_repeat":
        seconds = parse_custom_interval(text)

        if seconds is None:
            await message.reply_text(
                "❌ Неверный интервал.\n\n"
                "Примеры:\n"
                "1 час\n"
                "3 часа\n"
                "2 дня\n"
                "2 недели\n"
                "3 месяца\n"
                "6 месяцев\n\n"
                "Минимум — 1 час.\n"
                "Максимум — 6 месяцев."
            )
            return

        state["repeat_seconds"] = seconds
        state["repeat_type"] = "custom"
        state["step"] = "task_priority"

        await message.reply_text(
            "⭐ Выбери приоритет задачи.",
            reply_markup=priority_keyboard(),
        )
        return

    # Дата и время плана дня

    if step == "plan_datetime":
        try:
            dt = datetime.strptime(
                text,
                "%d.%m.%Y %H:%M",
            ).replace(tzinfo=get_user_timezone(user_id))

            if dt <= local_now(user_id):
                raise ValueError

        except ValueError:
            await message.reply_text(
                "❌ Неверная дата.\n"
                "Напиши будущую дату в формате ДД.ММ.ГГГГ ЧЧ:ММ."
            )
            return

        reminder_id = add_reminder(
            user_id=user_id,
            chat_id=chat_id,
            text=state["text"],
            remind_at=dt,
            category="plan",
        )

        schedule_reminder(
            context.application,
            reminder_id,
        )

        user_states.pop(user_id, None)

        await message.reply_text(
            "✅ Дело добавлено в план дня!\n\n"
            f"📝 {state['text']}\n"
            f"🕒 {dt.strftime('%d.%m.%Y %H:%M')}",
            reply_markup=MAIN_MENU,
        )
        return

    # Имя именинника

    if step == "birthday_name":
        if len(text) > 100:
            await message.reply_text("Имя слишком длинное.")
            return

        state["name"] = text
        state["step"] = "birthday_date"

        await message.reply_text(
            "🎂 Напиши дату рождения.\n\n"
            "Формат: ДД.ММ\n"
            "Например: 25.12"
        )
        return

    # Дата рождения

    if step == "birthday_date":
        try:
            birthday = datetime.strptime(
                text,
                "%d.%m",
            )

            month = birthday.month
            day = birthday.day

            date(2000, month, day)

        except ValueError:
            await message.reply_text(
                "❌ Неверная дата.\n"
                "Пример: 25.12"
            )
            return

        add_birthday(
            user_id,
            chat_id,
            state["name"],
            month,
            day,
        )

        name = state["name"]
        user_states.pop(user_id, None)

        await message.reply_text(
            "🎂 ДЕНЬ РОЖДЕНИЯ ДОБАВЛЕН!\n\n"
            f"Именинник: {name}\n"
            f"Дата: {day:02d}.{month:02d}\n\n"
            "Я напомню:\n"
            "📅 За неделю\n"
            "📅 За 3 дня\n"
            "📅 За 1 день\n"
            "🎉 В сам день рождения",
            reply_markup=MAIN_MENU,
        )
        return


# ============================================================
# 18. INLINE-КНОПКИ
# ============================================================

async def handle_callback(update, context):
    query = update.callback_query

    await query.answer()

    user_id = query.from_user.id
    data = query.data

    register_user(
        user_id,
        query.message.chat_id,
    )

    # Главное меню

    if data == "home":
        user_states.pop(user_id, None)

        await query.edit_message_text(
            "🏠 Главное меню.\n\n"
            "Используй кнопки меню внизу экрана."
        )
        return

    # Настройки часового пояса

    if data == "timezone:change":
        await change_timezone(update, context)
        return

    # Добавление дня рождения

    if data == "birthday:add":
        user_states[user_id] = {
            "step": "birthday_name",
        }

        await query.message.reply_text(
            "🎂 Как зовут именинника?",
            reply_markup=back_keyboard(),
        )
        return

    # Удаление дня рождения

    if data.startswith("birthday:del:"):
        try:
            birthday_id = int(data.split(":")[2])
        except ValueError:
            return

        deleted = delete_birthday(
            birthday_id,
            user_id,
        )

        await query.edit_message_text(
            "🗑 День рождения удалён."
            if deleted
            else "Запись уже отсутствует."
        )
        return

    # Добавление дела в план

    if data == "plan:add":
        user_states[user_id] = {
            "step": "plan_text",
            "category": "plan",
        }

        await query.message.reply_text(
            "📅 Напиши название дела.",
            reply_markup=back_keyboard(),
        )
        return

    # Повторение

    if data.startswith("repeat:"):
        state = user_states.get(user_id)

        if not state or state.get("step") != "task_repeat":
            return

        repeat = data.split(":", 1)[1]

        if repeat == "custom":
            state["step"] = "task_custom_repeat"

            await query.edit_message_text(
                "🔁 СОБСТВЕННОЕ ПОВТОРЕНИЕ\n\n"
                "Напиши интервал.\n\n"
                "Примеры:\n"
                "1 час\n"
                "3 часа\n"
                "2 дня\n"
                "2 недели\n"
                "3 месяца\n"
                "6 месяцев\n\n"
                "Минимум: 1 час.\n"
                "Максимум: 6 месяцев."
            )
            return

        if repeat not in (
            "none",
            "daily",
            "weekly",
            "monthly",
        ):
            return

        state["repeat_type"] = repeat
        state["repeat_seconds"] = 0
        state["step"] = "task_priority"

        await query.edit_message_text(
            "⭐ Выбери приоритет задачи:",
            reply_markup=priority_keyboard(),
        )
        return

    # Приоритет

    if data.startswith("priority:"):
        state = user_states.get(user_id)

        if not state or state.get("step") != "task_priority":
            return

        priority = data.split(":", 1)[1]

        if priority not in ("low", "medium", "high"):
            return

        state["priority"] = priority
        state["step"] = "task_advance"

        await query.edit_message_text(
            "⏰ Нужно ли предупредить заранее?",
            reply_markup=advance_keyboard(),
        )
        return

    # Предварительное уведомление и создание задач

    if data.startswith("advance:"):
        state = user_states.get(user_id)

        if not state or state.get("step") != "task_advance":
            return

        try:
            advance = int(data.split(":", 1)[1])
        except ValueError:
            return

        if advance not in (0, 5, 10, 30):
            return

        created = []

        for dt in state["dates"]:
            reminder_id = add_reminder(
                user_id=user_id,
                chat_id=query.message.chat_id,
                text=state["text"],
                remind_at=dt,
                repeat_type=state["repeat_type"],
                priority=state["priority"],
                advance=advance,
                repeat_seconds=state["repeat_seconds"],
            )

            schedule_reminder(
                context.application,
                reminder_id,
            )

            created.append(dt)

        task_text = state["text"]
        repeat_name = state["repeat_type"]

        user_states.pop(user_id, None)

        date_lines = "\n".join(
            f"• {dt.strftime('%d.%m.%Y %H:%M')}"
            for dt in created
        )

        await query.edit_message_text(
            "✅ ЗАДАЧА СОЗДАНА!\n\n"
            f"📝 {task_text}\n\n"
            f"📅 Времена:\n{date_lines}\n\n"
            f"🔁 Повторение: {repeat_name}\n"
            f"⏰ Предупреждение: {advance} минут\n\n"
            f"Создано напоминаний: {len(created)}"
        )
        return

    # Выполнение задачи

    if data.startswith("done:"):
        try:
            reminder_id = int(data.split(":", 1)[1])
        except ValueError:
            return

        reminder = complete_reminder(
            reminder_id,
            user_id,
        )

        if not reminder:
            await query.edit_message_text(
                "Задача уже выполнена или удалена."
            )
            return

        remove_jobs(
            context.application,
            reminder_id,
        )

        next_message = ""

        repeat = reminder["repeat_type"]

        if repeat in (
            "daily",
            "weekly",
            "monthly",
            "custom",
        ):
            old_date = datetime.fromisoformat(
                reminder["remind_at"]
            ).astimezone(UTC)

            old_local = old_date.astimezone(
                get_user_timezone(user_id)
            )

            next_date = calculate_next_date(
                old_local,
                repeat,
                user_id,
                reminder["repeat_seconds"],
            )

            if next_date:
                next_id = add_reminder(
                    user_id=reminder["user_id"],
                    chat_id=reminder["chat_id"],
                    text=reminder["text"],
                    remind_at=next_date,
                    repeat_type=repeat,
                    priority=reminder["priority"],
                    advance=reminder["remind_before_minutes"],
                    repeat_seconds=reminder["repeat_seconds"],
                    category=reminder["category"],
                )

                schedule_reminder(
                    context.application,
                    next_id,
                )

                next_message = (
                    "\n\n🔁 Следующее повторение:\n"
                    f"{next_date.strftime('%d.%m.%Y %H:%M')}"
                )

        await query.edit_message_text(
            "✅ Задача отмечена как выполненная!"
            + next_message
        )
        return

    # Удаление задачи

    if data.startswith("delete:"):
        try:
            reminder_id = int(data.split(":", 1)[1])
        except ValueError:
            return

        deleted = delete_reminder(
            reminder_id,
            user_id,
        )

        remove_jobs(
            context.application,
            reminder_id,
        )

        await query.edit_message_text(
            "🗑 Задача удалена."
            if deleted
            else "Задача уже отсутствует."
        )
        return


# ============================================================
# 19. КОМАНДЫ
# ============================================================

async def start(update, context):
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    user_states.pop(user_id, None)

    register_user(user_id, chat_id)

    schedule_user_daily_jobs(
        context.application,
        user_id,
        chat_id,
    )

    await update.message.reply_text(
        "👋 ПРИВЕТ! Я ТВОЙ ПЛАНИРОВЩИК.\n\n"

        "Я помогу организовать твои дела и ничего не забывать.\n\n"

        "Мои возможности:\n\n"
        "➕ Создание задач\n"
        "🔁 Настраиваемые повторения\n"
        "⏰ Предупреждения заранее\n"
        "📅 Несколько времён для задач\n"
        "🎂 Дни рождения\n"
        "📋 План дня\n"
        "📊 Статистика\n"
        "🌍 Индивидуальные часовые пояса\n"
        "❓ Подробная помощь\n\n"

        "Выбирай нужный раздел!",
        reply_markup=MAIN_MENU,
    )


async def cancel(update, context):
    user_states.pop(
        update.effective_user.id,
        None,
    )

    await update.message.reply_text(
        "🏠 Главное меню.",
        reply_markup=MAIN_MENU,
    )


# ============================================================
# 20. ВОССТАНОВЛЕНИЕ ПРИ ЗАПУСКЕ
# ============================================================

async def post_init(application):
    init_db()

    await restore_reminders(application)

    with get_db() as conn:
        users = conn.execute("""
            SELECT user_id, chat_id
            FROM users
        """).fetchall()

    for user in users:
        try:
            schedule_user_daily_jobs(
                application,
                user["user_id"],
                user["chat_id"],
            )

        except Exception:
            logger.exception(
                "Ошибка восстановления расписания пользователя"
            )

    logger.info(
        "Бот успешно запущен. Часовые пояса включены."
    )


# ============================================================
# 21. ЗАПУСК
# ============================================================

def main():
    if not TOKEN:
        raise RuntimeError(
            "Не найден токен BOT_TOKEN. "
            "Добавь его в переменные окружения FadeHost."
        )

    application = (
        Application.builder()
        .token(TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(
        CommandHandler("start", start)
    )

    application.add_handler(
        CommandHandler("cancel", cancel)
    )

    application.add_handler(
        CallbackQueryHandler(handle_callback)
    )

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_text,
        )
    )

    logger.info("Запуск Telegram-бота...")

    application.run_polling()


if __name__ == "__main__":
    main()
