import os
import re
import sqlite3
import logging
import calendar

from pathlib import Path
from datetime import (
    datetime, timedelta, timezone, time, date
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


# =====================================================
# 1. НАСТРОЙКИ
# =====================================================

load_dotenv()

TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
    or os.getenv("TOKEN")
)

DB_PATH = Path(os.getenv("DB_PATH", "reminders.db"))

DEFAULT_TIMEZONE = os.getenv(
    "TIMEZONE",
    "Europe/Moscow"
)

UTC = timezone.utc

DB_PATH.parent.mkdir(parents=True, exist_ok=True)

if not TOKEN:
    raise RuntimeError("Не найден токен BOT_TOKEN")


logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)

user_states = {}


# =====================================================
# 2. ЧАСОВЫЕ ПОЯСА
# =====================================================

def get_timezone(name):
    name = name.strip()

    if name.upper() == "UTC":
        return UTC

    match = re.fullmatch(
        r"UTC([+-])(\d{1,2})(?::?(\d{2}))?",
        name,
        re.IGNORECASE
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
            timedelta(
                minutes=sign * (hours * 60 + minutes)
            )
        )

    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Неизвестный часовой пояс")


def get_user_timezone(user_id):
    with get_db() as conn:
        row = conn.execute(
            "SELECT timezone FROM users WHERE user_id = ?",
            (user_id,)
        ).fetchone()

    if row:
        try:
            return get_timezone(row["timezone"])
        except ValueError:
            pass

    return get_timezone(DEFAULT_TIMEZONE)


def get_timezone_name(user_id):
    with get_db() as conn:
        row = conn.execute(
            "SELECT timezone FROM users WHERE user_id = ?",
            (user_id,)
        ).fetchone()

    return row["timezone"] if row else DEFAULT_TIMEZONE


def local_now(user_id):
    return datetime.now(get_user_timezone(user_id))


def to_utc(dt):
    return dt.astimezone(UTC)


def from_utc(value, user_id):
    dt = datetime.fromisoformat(value)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)

    return dt.astimezone(get_user_timezone(user_id))


# =====================================================
# 3. БАЗА ДАННЫХ
# =====================================================

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                timezone TEXT NOT NULL
            )
        """)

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
                remind_before_minutes INTEGER DEFAULT 0
            )
        """)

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

        # Миграция старой базы без удаления данных.

        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(reminders)"
            ).fetchall()
        }

        additions = {
            "completed": "INTEGER DEFAULT 0",
            "repeat_type": "TEXT DEFAULT 'none'",
            "priority": "TEXT DEFAULT 'medium'",
            "remind_before_minutes": "INTEGER DEFAULT 0",
        }

        for name, definition in additions.items():
            if name not in columns:
                conn.execute(
                    f"ALTER TABLE reminders ADD COLUMN {name} {definition}"
                )

        # Перенос старых пользователей в новую таблицу настроек.
        old_users = conn.execute("""
            SELECT DISTINCT user_id, chat_id
            FROM reminders
        """).fetchall()

        for user in old_users:
            conn.execute("""
                INSERT OR IGNORE INTO users
                (user_id, chat_id, timezone)
                VALUES (?, ?, ?)
            """, (
                user["user_id"],
                user["chat_id"],
                DEFAULT_TIMEZONE
            ))

        # Перевод старых дат в UTC.
        rows = conn.execute("""
            SELECT id, remind_at
            FROM reminders
        """).fetchall()

        for row in rows:
            try:
                old_dt = datetime.fromisoformat(row["remind_at"])

                if old_dt.tzinfo is None:
                    old_dt = old_dt.replace(
                        tzinfo=get_timezone(DEFAULT_TIMEZONE)
                    )

                utc_dt = old_dt.astimezone(UTC)

                conn.execute("""
                    UPDATE reminders
                    SET remind_at = ?
                    WHERE id = ?
                """, (
                    utc_dt.isoformat(),
                    row["id"]
                ))

            except Exception:
                logger.exception(
                    "Не удалось преобразовать дату задачи %s",
                    row["id"]
                )


def register_user(user_id, chat_id):
    with get_db() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO users
            (user_id, chat_id, timezone)
            VALUES (?, ?, ?)
        """, (
            user_id,
            chat_id,
            DEFAULT_TIMEZONE
        ))

        conn.execute("""
            UPDATE users
            SET chat_id = ?
            WHERE user_id = ?
        """, (chat_id, user_id))


# =====================================================
# 4. КЛАВИАТУРЫ
# =====================================================

MAIN_MENU = ReplyKeyboardMarkup(
    [
        ["➕ Добавить задачу", "📋 Мои задачи"],
        ["🎂 Дни рождения", "📊 Статистика"],
        ["☀️ Дайджест", "⚙️ Настройки"],
        ["❌ Отмена"],
    ],
    resize_keyboard=True
)


def back_keyboard():
    return ReplyKeyboardMarkup(
        [["⬅️ Назад"]],
        resize_keyboard=True
    )


def repeat_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "Без повтора", callback_data="repeat:none"
        )],
        [InlineKeyboardButton(
            "Каждый день", callback_data="repeat:daily"
        )],
        [InlineKeyboardButton(
            "Каждую неделю", callback_data="repeat:weekly"
        )],
        [InlineKeyboardButton(
            "Каждый месяц", callback_data="repeat:monthly"
        )],
    ])


def priority_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "🟢 Низкий", callback_data="priority:low"
        )],
        [InlineKeyboardButton(
            "🟡 Средний", callback_data="priority:medium"
        )],
        [InlineKeyboardButton(
            "🔴 Высокий", callback_data="priority:high"
        )],
    ])


def advance_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "Без предупреждения", callback_data="advance:0"
        )],
        [
            InlineKeyboardButton(
                "5 минут", callback_data="advance:5"
            ),
            InlineKeyboardButton(
                "10 минут", callback_data="advance:10"
            ),
        ],
        [InlineKeyboardButton(
            "30 минут", callback_data="advance:30"
        )],
    ])


def reminder_keyboard(reminder_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ Выполнено",
                callback_data=f"done:{reminder_id}"
            ),
            InlineKeyboardButton(
                "🗑 Удалить",
                callback_data=f"delete:{reminder_id}"
            )
        ]
    ])


def settings_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "🌍 Изменить часовой пояс",
            callback_data="timezone:change"
        )],
        [InlineKeyboardButton(
            "⬅️ Главное меню",
            callback_data="home"
        )]
    ])


# =====================================================
# 5. ЗАДАЧИ
# =====================================================

def add_reminder(
    user_id,
    chat_id,
    text,
    remind_at,
    repeat_type,
    priority,
    advance
):
    with get_db() as conn:
        cursor = conn.execute("""
            INSERT INTO reminders (
                user_id, chat_id, text, remind_at,
                sent, completed, repeat_type,
                priority, remind_before_minutes
            )
            VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?)
        """, (
            user_id,
            chat_id,
            text,
            to_utc(remind_at).isoformat(),
            repeat_type,
            priority,
            advance
        ))

        return cursor.lastrowid


def get_reminder(reminder_id):
    with get_db() as conn:
        return conn.execute("""
            SELECT *
            FROM reminders
            WHERE id = ?
        """, (reminder_id,)).fetchone()


def get_user_reminders(user_id):
    with get_db() as conn:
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


# =====================================================
# 6. ПОВТОРЯЮЩИЕСЯ ЗАДАЧИ
# =====================================================

def add_month(dt):
    month = dt.month + 1
    year = dt.year

    if month > 12:
        month = 1
        year += 1

    day = min(
        dt.day,
        calendar.monthrange(year, month)[1]
    )

    return dt.replace(
        year=year,
        month=month,
        day=day
    )


def calculate_next_date(old_date, repeat_type, user_id):
    tz = get_user_timezone(user_id)
    old_date = old_date.astimezone(tz)

    if repeat_type == "daily":
        next_date = old_date + timedelta(days=1)

    elif repeat_type == "weekly":
        next_date = old_date + timedelta(weeks=1)

    elif repeat_type == "monthly":
        next_date = add_month(old_date)

    else:
        return None

    now = datetime.now(tz)

    for _ in range(2400):
        if next_date > now:
            return next_date

        if repeat_type == "daily":
            next_date += timedelta(days=1)

        elif repeat_type == "weekly":
            next_date += timedelta(weeks=1)

        else:
            next_date = add_month(next_date)

    return next_date


# =====================================================
# 7. ПЛАНИРОВЩИК
# =====================================================

def remove_jobs(application, reminder_id):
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
        logger.error("JobQueue недоступен")
        return

    remove_jobs(application, reminder_id)

    remind_at = datetime.fromisoformat(
        reminder["remind_at"]
    ).astimezone(UTC)

    now = datetime.now(UTC)

    delay = max(
        0,
        (remind_at - now).total_seconds()
    )

    queue.run_once(
        send_reminder,
        when=delay,
        data=reminder_id,
        name=f"reminder_main_{reminder_id}"
    )

    advance = reminder["remind_before_minutes"]

    if advance > 0:
        early_at = remind_at - timedelta(minutes=advance)

        if early_at > now:
            queue.run_once(
                send_early_reminder,
                when=(early_at - now).total_seconds(),
                data=reminder_id,
                name=f"reminder_early_{reminder_id}"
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
            )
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
        "high": "🔴 Высокий"
    }

    try:
        await context.bot.send_message(
            chat_id=reminder["chat_id"],
            text=(
                "🔔 НАПОМИНАНИЕ!\n\n"
                f"📝 {reminder['text']}\n"
                f"⭐ Приоритет: "
                f"{priorities.get(reminder['priority'], 'Средний')}"
            ),
            reply_markup=reminder_keyboard(reminder_id)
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
            reminder["id"]
        )

    logger.info(
        "Восстановлено задач: %s",
        len(reminders)
    )


# =====================================================
# 8. СПИСОК ЗАДАЧ
# =====================================================

async def show_tasks(message, user_id):
    reminders = get_user_reminders(user_id)

    if not reminders:
        await message.reply_text(
            "📭 Активных задач пока нет.",
            reply_markup=MAIN_MENU
        )
        return

    await message.reply_text(
        f"📋 Твои задачи: {len(reminders)}",
        reply_markup=MAIN_MENU
    )

    priorities = {
        "low": "🟢 Низкий",
        "medium": "🟡 Средний",
        "high": "🔴 Высокий"
    }

    repeats = {
        "none": "Нет",
        "daily": "Каждый день",
        "weekly": "Каждую неделю",
        "monthly": "Каждый месяц"
    }

    for reminder in reminders[:30]:
        dt = from_utc(reminder["remind_at"], user_id)

        await message.reply_text(
            f"📝 {reminder['text']}\n\n"
            f"📅 {dt.strftime('%d.%m.%Y в %H:%M')}\n"
            f"⭐ {priorities.get(reminder['priority'], 'Средний')}\n"
            f"🔁 {repeats.get(reminder['repeat_type'], 'Нет')}\n"
            f"⏰ Статус: "
            f"{'Отправлено' if reminder['sent'] else 'Ожидает'}",
            reply_markup=reminder_keyboard(reminder["id"])
        )


# =====================================================
# 9. СТАТИСТИКА
# =====================================================

def get_statistics(user_id):
    with get_db() as conn:
        completed = conn.execute("""
            SELECT COUNT(*) AS n
            FROM reminders
            WHERE user_id = ? AND completed = 1
        """, (user_id,)).fetchone()["n"]

        active = conn.execute("""
            SELECT COUNT(*) AS n
            FROM reminders
            WHERE user_id = ? AND completed = 0
        """, (user_id,)).fetchone()["n"]

        overdue = conn.execute("""
            SELECT COUNT(*) AS n
            FROM reminders
            WHERE user_id = ?
              AND completed = 0
              AND remind_at < ?
        """, (
            user_id,
            datetime.now(UTC).isoformat()
        )).fetchone()["n"]

    return completed, active, overdue


# =====================================================
# 10. ДАЙДЖЕСТ
# =====================================================

async def send_digest_for_user(context, user_id, chat_id):
    today = local_now(user_id).date()

    reminders = get_user_reminders(user_id)

    today_reminders = []

    for reminder in reminders:
        dt = from_utc(reminder["remind_at"], user_id)

        if dt.date() == today:
            today_reminders.append((reminder, dt))

    if not today_reminders:
        return

    lines = [
        "☀️ ДОБРОЕ УТРО!\n",
        "Твои задачи на сегодня:\n"
    ]

    for index, (reminder, dt) in enumerate(
        today_reminders,
        start=1
    ):
        lines.append(
            f"{index}. {dt.strftime('%H:%M')} — "
            f"{reminder['text']}"
        )

    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text="\n".join(lines)
        )

    except Exception:
        logger.exception("Ошибка дайджеста")


async def daily_digest(context):
    user_id, chat_id = context.job.data

    await send_digest_for_user(
        context,
        user_id,
        chat_id
    )


# =====================================================
# 11. ДНИ РОЖДЕНИЯ
# =====================================================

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
            day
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

        return cursor.rowcount > 0


def next_birthday(month, day, today):
    year = today.year

    try:
        birthday = date(year, month, day)
    except ValueError:
        return None

    if birthday < today:
        year += 1

        try:
            birthday = date(year, month, day)
        except ValueError:
            return None

    return birthday


async def birthday_daily_check(context):
    user_id, chat_id = context.job.data

    today = local_now(user_id).date()

    birthdays = get_birthdays(user_id)

    for birthday in birthdays:
        target = next_birthday(
            birthday["month"],
            birthday["day"],
            today
        )

        if target is None:
            continue

        days_left = (target - today).days

        if days_left not in (7, 3, 1):
            continue

        if days_left == 7:
            text = (
                "🎂 СКОРО ДЕНЬ РОЖДЕНИЯ!\n\n"
                f"Через неделю день рождения у: "
                f"{birthday['name']}!"
            )

        elif days_left == 3:
            text = (
                "🎉 УЖЕ СОВСЕМ СКОРО!\n\n"
                f"Через 3 дня день рождения у: "
                f"{birthday['name']}!"
            )

        else:
            text = (
                "🎁 НЕ ЗАБУДЬ!\n\n"
                f"Завтра день рождения у: "
                f"{birthday['name']}!"
            )

        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=text
            )

        except Exception:
            logger.exception("Ошибка уведомления о дне рождения")


async def show_birthdays(message, user_id):
    birthdays = get_birthdays(user_id)

    keyboard = [
        [InlineKeyboardButton(
            "➕ Добавить день рождения",
            callback_data="birthday:add"
        )]
    ]

    lines = ["🎂 ТВОИ ДНИ РОЖДЕНИЯ\n"]

    for birthday in birthdays[:30]:
        lines.append(
            f"🎈 {birthday['name']} — "
            f"{birthday['day']:02d}.{birthday['month']:02d}"
        )

        keyboard.append([
            InlineKeyboardButton(
                f"🗑 Удалить: {birthday['name'][:25]}",
                callback_data=f"birthday:del:{birthday['id']}"
            )
        ])

    if not birthdays:
        lines.append("Пока нет добавленных дней рождения.")

    keyboard.append([
        InlineKeyboardButton(
            "⬅️ Главное меню",
            callback_data="home"
        )
    ])

    await message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


# =====================================================
# 12. ПЕРСОНАЛЬНЫЕ ЕЖЕДНЕВНЫЕ ЗАДАЧИ
# =====================================================

def schedule_user_daily_jobs(application, user_id, chat_id):
    queue = application.job_queue

    for name in (
        f"digest_{user_id}",
        f"birthdays_{user_id}"
    ):
        for job in queue.get_jobs_by_name(name):
            job.schedule_removal()

    tz = get_user_timezone(user_id)

    queue.run_daily(
        daily_digest,
        time=time(hour=8, minute=0, tzinfo=tz),
        data=(user_id, chat_id),
        name=f"digest_{user_id}"
    )

    queue.run_daily(
        birthday_daily_check,
        time=time(hour=9, minute=0, tzinfo=tz),
        data=(user_id, chat_id),
        name=f"birthdays_{user_id}"
    )


# =====================================================
# 13. НАСТРОЙКИ
# =====================================================

async def show_settings(message, user_id):
    timezone_name = get_timezone_name(user_id)

    await message.reply_text(
        "⚙️ НАСТРОЙКИ\n\n"
        f"🌍 Текущий часовой пояс:\n"
        f"{timezone_name}\n\n"
        "Все новые задачи и ежедневные уведомления "
        "используют твой часовой пояс.",
        reply_markup=settings_keyboard()
    )


async def change_timezone(update, context):
    query = update.callback_query
    user_id = query.from_user.id

    user_states[user_id] = {
        "step": "timezone"
    }

    await query.edit_message_text(
        "🌍 ИЗМЕНЕНИЕ ЧАСОВОГО ПОЯСА\n\n"
        "Напиши свой часовой пояс.\n\n"
        "Примеры:\n"
        "Europe/Berlin\n"
        "Asia/Yekaterinburg\n"
        "Europe/Moscow\n"
        "UTC+5\n"
        "UTC-4\n\n"
        "Для Германии лучше писать Europe/Berlin, "
        "чтобы летнее и зимнее время менялось автоматически."
    )


async def save_timezone(update, context, value):
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    try:
        tz = get_timezone(value)
    except ValueError:
        await update.message.reply_text(
            "❌ Не удалось распознать часовой пояс.\n\n"
            "Попробуй, например: Europe/Berlin или UTC+5."
        )
        return

    with get_db() as conn:
        conn.execute("""
            UPDATE users
            SET timezone = ?
            WHERE user_id = ?
        """, (value, user_id))

    user_states.pop(user_id, None)

    schedule_user_daily_jobs(
        context.application,
        user_id,
        chat_id
    )

    await update.message.reply_text(
        "✅ Часовой пояс успешно изменён!\n\n"
        f"🌍 {value}\n"
        f"🕒 Текущее время: "
        f"{datetime.now(tz).strftime('%d.%m.%Y %H:%M')}",
        reply_markup=MAIN_MENU
    )


# =====================================================
# 14. СОЗДАНИЕ ЗАДАЧ
# =====================================================

async def start_task(message, user_id):
    user_states[user_id] = {
        "step": "task_text"
    }

    await message.reply_text(
        "📝 Напиши название задачи.",
        reply_markup=back_keyboard()
    )


async def start_birthday(message, user_id):
    user_states[user_id] = {
        "step": "birthday_name"
    }

    await message.reply_text(
        "🎂 Как зовут именинника?",
        reply_markup=back_keyboard()
    )


# =====================================================
# 15. ОБРАБОТКА ТЕКСТОВ
# =====================================================

async def handle_text(update, context):
    message = update.message
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    text = message.text.strip()

    register_user(user_id, chat_id)

    # Назад
    if text == "⬅️ Назад":
        user_states.pop(user_id, None)

        await message.reply_text(
            "Главное меню.",
            reply_markup=MAIN_MENU
        )
        return

    # Отмена
    if text == "❌ Отмена":
        user_states.pop(user_id, None)

        await message.reply_text(
            "Действие отменено.",
            reply_markup=MAIN_MENU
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

    if text == "📊 Статистика":
        user_states.pop(user_id, None)

        completed, active, overdue = get_statistics(user_id)

        await message.reply_text(
            "📊 ТВОЯ СТАТИСТИКА\n\n"
            f"✅ Выполнено: {completed}\n"
            f"📌 Активных: {active}\n"
            f"⚠️ Просроченных: {overdue}",
            reply_markup=MAIN_MENU
        )
        return

    if text == "☀️ Дайджест":
        user_states.pop(user_id, None)

        await send_digest_for_user(
            context,
            user_id,
            chat_id
        )

        return

    if text == "⚙️ Настройки":
        user_states.pop(user_id, None)
        await show_settings(message, user_id)
        return

    state = user_states.get(user_id)

    if not state:
        await message.reply_text(
            "Выбери действие в меню.",
            reply_markup=MAIN_MENU
        )
        return

    step = state["step"]

    # Часовой пояс
    if step == "timezone":
        await save_timezone(update, context, text)
        return

    # Название задачи
    if step == "task_text":
        if not text or len(text) > 500:
            await message.reply_text(
                "Название должно содержать от 1 до 500 символов."
            )
            return

        state["text"] = text
        state["step"] = "task_datetime"

        await message.reply_text(
            "📅 Введи дату и время.\n\n"
            "Формат: ДД.ММ.ГГГГ ЧЧ:ММ\n"
            "Например: 10.12.2026 18:30\n\n"
            f"Твой часовой пояс: {get_timezone_name(user_id)}"
        )
        return

    # Дата задачи
    if step == "task_datetime":
        try:
            dt = datetime.strptime(
                text,
                "%d.%m.%Y %H:%M"
            ).replace(tzinfo=get_user_timezone(user_id))

            if dt <= local_now(user_id):
                raise ValueError

        except ValueError:
            await message.reply_text(
                "❌ Неверная дата или время.\n"
                "Введи будущую дату в формате ДД.ММ.ГГГГ ЧЧ:ММ."
            )
            return

        state["remind_at"] = dt
        state["step"] = "task_repeat"

        await message.reply_text(
            "🔁 Как часто повторять задачу?",
            reply_markup=repeat_keyboard()
        )
        return

    # Имя именинника
    if step == "birthday_name":
        if len(text) > 100:
            await message.reply_text(
                "Имя слишком длинное."
            )
            return

        state["name"] = text
        state["step"] = "birthday_date"

        await message.reply_text(
            "📅 Напиши дату рождения.\n\n"
            "Формат: ДД.ММ\n"
            "Например: 25.12"
        )
        return

    # Дата рождения
    if step == "birthday_date":
        try:
            birthday = datetime.strptime(
                text,
                "%d.%m"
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
            day
        )

        user_states.pop(user_id, None)

        await message.reply_text(
            "🎂 День рождения успешно добавлен!\n\n"
            f"Именинник: {state['name']}\n"
            f"Дата: {day:02d}.{month:02d}\n\n"
            "Я напомню за неделю, 3 дня и 1 день.",
            reply_markup=MAIN_MENU
        )
        return


# =====================================================
# 16. INLINE-КНОПКИ
# =====================================================

async def handle_callback(update, context):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    data = query.data

    # Главное меню
    if data == "home":
        user_states.pop(user_id, None)

        await query.edit_message_text(
            "🏠 Главное меню."
        )
        return

    # Настройки времени
    if data == "timezone:change":
        await change_timezone(update, context)
        return

    # Добавить день рождения
    if data == "birthday:add":
        user_states[user_id] = {
            "step": "birthday_name"
        }

        await query.message.reply_text(
            "🎂 Как зовут именинника?",
            reply_markup=back_keyboard()
        )
        return

    # Удалить день рождения
    if data.startswith("birthday:del:"):
        try:
            birthday_id = int(data.split(":")[2])
        except ValueError:
            return

        deleted = delete_birthday(
            birthday_id,
            user_id
        )

        await query.edit_message_text(
            "🗑 День рождения удалён."
            if deleted
            else "Запись уже отсутствует."
        )
        return

    # Повторение
    if data.startswith("repeat:"):
        state = user_states.get(user_id)

        if not state or state.get("step") != "task_repeat":
            return

        repeat = data.split(":")[1]

        if repeat not in ("none", "daily", "weekly", "monthly"):
            return

        state["repeat_type"] = repeat
        state["step"] = "task_priority"

        await query.edit_message_text(
            "⭐ Выбери приоритет:",
            reply_markup=priority_keyboard()
        )
        return

    # Приоритет
    if data.startswith("priority:"):
        state = user_states.get(user_id)

        if not state or state.get("step") != "task_priority":
            return

        priority = data.split(":")[1]

        if priority not in ("low", "medium", "high"):
            return

        state["priority"] = priority
        state["step"] = "task_advance"

        await query.edit_message_text(
            "⏰ Нужно ли предупредить заранее?",
            reply_markup=advance_keyboard()
        )
        return

    # Предупреждение
    if data.startswith("advance:"):
        state = user_states.get(user_id)

        if not state or state.get("step") != "task_advance":
            return

        try:
            advance = int(data.split(":")[1])
        except ValueError:
            return

        if advance not in (0, 5, 10, 30):
            return

        reminder_id = add_reminder(
            user_id,
            query.message.chat_id,
            state["text"],
            state["remind_at"],
            state["repeat_type"],
            state["priority"],
            advance
        )

        schedule_reminder(
            context.application,
            reminder_id
        )

        text = state["text"]
        dt = state["remind_at"]

        user_states.pop(user_id, None)

        await query.edit_message_text(
            "✅ ЗАДАЧА СОЗДАНА!\n\n"
            f"📝 {text}\n"
            f"📅 {dt.strftime('%d.%m.%Y %H:%M')}\n"
            f"🔁 Повтор: {state['repeat_type']}\n"
            f"⏰ Предупреждение: {advance} минут"
        )
        return

    # Выполнение
    if data.startswith("done:"):
        try:
            reminder_id = int(data.split(":")[1])
        except ValueError:
            return

        reminder = complete_reminder(
            reminder_id,
            user_id
        )

        if not reminder:
            await query.edit_message_text(
                "Задача уже выполнена или удалена."
            )
            return

        remove_jobs(
            context.application,
            reminder_id
        )

        next_message = ""

        repeat = reminder["repeat_type"]

        if repeat in ("daily", "weekly", "monthly"):
            old_date = datetime.fromisoformat(
                reminder["remind_at"]
            ).astimezone(UTC)

            old_local = old_date.astimezone(
                get_user_timezone(user_id)
            )

            next_date = calculate_next_date(
                old_local,
                repeat,
                user_id
            )

            if next_date:
                next_id = add_reminder(
                    reminder["user_id"],
                    reminder["chat_id"],
                    reminder["text"],
                    next_date,
                    repeat,
                    reminder["priority"],
                    reminder["remind_before_minutes"]
                )

                schedule_reminder(
                    context.application,
                    next_id
                )

                next_message = (
                    "\n\n🔁 Следующее повторение:\n"
                    f"{next_date.strftime('%d.%m.%Y %H:%M')}"
                )

        await query.edit_message_text(
            "✅ Задача выполнена!" + next_message
        )
        return

    # Удаление
    if data.startswith("delete:"):
        try:
            reminder_id = int(data.split(":")[1])
        except ValueError:
            return

        deleted = delete_reminder(
            reminder_id,
            user_id
        )

        remove_jobs(
            context.application,
            reminder_id
        )

        await query.edit_message_text(
            "🗑 Задача удалена."
            if deleted
            else "Задача уже отсутствует."
        )
        return


# =====================================================
# 17. КОМАНДЫ
# =====================================================

async def start(update, context):
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    user_states.pop(user_id, None)

    register_user(user_id, chat_id)

    schedule_user_daily_jobs(
        context.application,
        user_id,
        chat_id
    )

    await update.message.reply_text(
        "👋 ПРИВЕТ! Я ТВОЙ ПЛАНИРОВЩИК.\n\n"
        "Я умею:\n\n"
        "➕ Создавать задачи\n"
        "🔁 Повторять задачи\n"
        "⏰ Напоминать заранее\n"
        "🎂 Напоминать о днях рождения\n"
        "☀️ Отправлять утренний дайджест\n"
        "📊 Вести статистику\n"
        "🌍 Работать с твоим часовым поясом\n\n"
        "Выбирай действие в меню!",
        reply_markup=MAIN_MENU
    )


async def cancel(update, context):
    user_states.pop(
        update.effective_user.id,
        None
    )

    await update.message.reply_text(
        "Действие отменено.",
        reply_markup=MAIN_MENU
    )


# =====================================================
# 18. ЗАПУСК
# =====================================================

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
                user["chat_id"]
            )
        except Exception:
            logger.exception(
                "Ошибка восстановления расписания пользователя"
            )

    logger.info("Бот успешно запущен")


def main():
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
            handle_text
        )
    )

    logger.info("Запуск бота...")

    application.run_polling()


if __name__ == "__main__":
    main()
