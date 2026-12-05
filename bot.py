python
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

logger = logging.getLogger(name)

user_states = {}

# Кнопки меню
BTN_ADD = "➕ Добавить задачу"
BTN_TASKS = "📋 Мои задачи"
BTN_PLAN = "📅 План дня"
BTN_BIRTHDAYS = "🎂 Дни рождения"
BTN_STATS = "📊 Статистика"
BTN_SETTINGS = "⚙️ Настройки"
BTN_HELP = "❓ Помощь"
BTN_BACK = "⬅️ Назад"

# Свой повтор: от 1 часа до раза в 6 месяцев
MAX_CUSTOM = {
    "hours": 720,   # 30 дней, для большего используй дни
    "days": 182,
    "weeks": 26,
    "months": 6,
}

UNIT_FORMS = {
    "hours": ("час", "часа", "часов"),
    "days": ("день", "дня", "дней"),
    "weeks": ("неделя", "недели", "недель"),
    "months": ("месяц", "месяца", "месяцев"),
}

UNIT_SINGLE = {
    "hours": "Каждый час",
    "days": "Каждый день",
    "weeks": "Каждую неделю",
    "months": "Каждый месяц",
}

UNIT_BUTTONS = {
    "hours": "Часы",
    "days": "Дни",
    "weeks": "Недели",
    "months": "Месяцы",
}

MAX_TIMES_PER_TASK = 20
MAX_PLAN_ITEMS = 50

DATE_RE = re.compile(r"\d{1,2}\.\d{1,2}\.\d{4}")
TIME_RE = re.compile(r"\d{1,2}:\d{2}")
PLAN_LINE_RE = re.compile(r"^(\d{1,2})[:.](\d{2})\s*[-–—]?\s*(.+)$")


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
                remind_before_minutes INTEGER DEFAULT 0,
                repeat_value INTEGER DEFAULT 0,
                repeat_unit TEXT DEFAULT ''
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
            "repeat_value": "INTEGER DEFAULT 0",
            "repeat_unit": "TEXT DEFAULT ''",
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
        [BTN_ADD, BTN_TASKS],
        [BTN_PLAN, BTN_BIRTHDAYS],
        [BTN_STATS, BTN_SETTINGS],
        [BTN_HELP],
    ],
    resize_keyboard=True
)


def back_keyboard():
    return ReplyKeyboardMarkup(
        [[BTN_BACK]],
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
        [InlineKeyboardButton(
            "✏️ Свой вариант", callback_data="repeat:custom"
        )],
    ])


def unit_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                UNIT_BUTTONS["hours"], callback_data="repunit:hours"
            ),
            InlineKeyboardButton(
                UNIT_BUTTONS["days"], callback_data="repunit:days"
            ),
        ],
        [
            InlineKeyboardButton(
                UNIT_BUTTONS["weeks"], callback_data="repunit:weeks"
            ),
            InlineKeyboardButton(
                UNIT_BUTTONS["months"], callback_data="repunit:months"
            ),
        ],
        [InlineKeyboardButton(
            "↩️ Другие варианты", callback_data="repeat:menu"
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
        )]
    ])


def plan_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "➕ Составить план", callback_data="plan:new"
        )],
        [InlineKeyboardButton(
            "📋 План на сегодня", callback_data="plan:view:today"
        )],
        [InlineKeyboardButton(
            "📋 План на завтра", callback_data="plan:view:tomorrow"
        )],
    ])
def plan_date_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "Сегодня", callback_data="plan:today"
            ),
            InlineKeyboardButton(
                "Завтра", callback_data="plan:tomorrow"
            ),
        ],
        [InlineKeyboardButton(
            "📆 Другая дата", callback_data="plan:other"
        )],
    ])


def plan_edit_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "✅ Сохранить план", callback_data="plan:save"
        )],
        [InlineKeyboardButton(
            "🧹 Очистить список", callback_data="plan:clear"
        )],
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
    advance,
    repeat_value=0,
    repeat_unit=""
):
    with get_db() as conn:
        cursor = conn.execute("""
            INSERT INTO reminders (
                user_id, chat_id, text, remind_at,
                sent, completed, repeat_type,
                priority, remind_before_minutes,
                repeat_value, repeat_unit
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
            repeat_value,
            repeat_unit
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

def plural(n, forms):
    n = abs(n)

    if n % 10 == 1 and n % 100 != 11:
        return forms[0]

    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return forms[1]

    return forms[2]


def get_repeat_spec(repeat_type, value=0, unit=""):
    """Возвращает (единица, количество) или None, если повтора нет."""
    if repeat_type == "daily":
        return ("days", 1)

    if repeat_type == "weekly":
        return ("weeks", 1)

    if repeat_type == "monthly":
        return ("months", 1)

    if repeat_type == "custom" and unit in MAX_CUSTOM and value:
        return (unit, int(value))

    return None


def repeat_label(repeat_type, value=0, unit=""):
    spec = get_repeat_spec(repeat_type, value, unit)

    if not spec:
        return "Нет"

    unit, amount = spec

    if amount == 1:
        return UNIT_SINGLE[unit]

    return f"Каждые {amount} {plural(amount, UNIT_FORMS[unit])}"


def add_months(dt, count):
    total = dt.month - 1 + count
    year = dt.year + total // 12
    month = total % 12 + 1

    day = min(
        dt.day,
        calendar.monthrange(year, month)[1]
    )
return dt.replace(
        year=year,
        month=month,
        day=day
    )


def shift_date(base, unit, amount):
    if unit == "hours":
        shifted = base.astimezone(UTC) + timedelta(hours=amount)
        return shifted.astimezone(base.tzinfo)

    if unit == "days":
        return base + timedelta(days=amount)

    if unit == "weeks":
        return base + timedelta(weeks=amount)

    return add_months(base, amount)


def calculate_next_date(old_date, repeat_type, value, unit, user_id):
    spec = get_repeat_spec(repeat_type, value, unit)

    if not spec:
        return None

    unit, amount = spec

    tz = get_user_timezone(user_id)
    old_date = old_date.astimezone(tz)
    now = datetime.now(tz)

    for step in range(1, 5000):
        candidate = shift_date(old_date, unit, amount * step)

        if candidate > now:
            return candidate

    return None


# =====================================================
# 7. РАЗБОР ДАТ И ВРЕМЕНИ
# =====================================================

def parse_datetimes(text, tz):
    """
    Принимает одну или несколько дат/времён:
      10.12.2026 18:30
      10.12.2026 09:00, 14:00, 20:00
      10.12.2026 09:00
      11.12.2026 18:30
    """
    tokens = [t for t in re.split(r"[\s,;]+", text.strip()) if t]

    current_date = None
    result = set()

    for token in tokens:
        if DATE_RE.fullmatch(token):
            current_date = datetime.strptime(
                token, "%d.%m.%Y"
            ).date()

        elif TIME_RE.fullmatch(token):
            if current_date is None:
                raise ValueError("Сначала укажи дату")

            parsed = datetime.strptime(token, "%H:%M").time()

            result.add(
                datetime.combine(current_date, parsed, tzinfo=tz)
            )

        else:
            raise ValueError(f"Не понял: {token}")

    if not result:
        raise ValueError("Не найдено ни одного времени")

    return sorted(result)


def format_times(times, limit=15):
    lines = [
        f"• {dt.strftime('%d.%m.%Y %H:%M')}"
        for dt in times[:limit]
    ]

    if len(times) > limit:
        lines.append(f"… и ещё {len(times) - limit}")

    return "\n".join(lines)


# =====================================================
# 8. ПЛАНИРОВЩИК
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
# 9. СПИСОК ЗАДАЧ
# =====================================================

async def show_tasks(message, user_id):
    reminders = get_user_reminders(user_id)

    if not reminders:
        await message.reply_text(
            "📭 Активных задач пока нет.",
            reply_markup=back_keyboard()
        )
        return

    await message.reply_text(
        f"📋 Твои задачи: {len(reminders)}",
        reply_markup=back_keyboard()
    )

    priorities = {
        "low": "🟢 Низкий",
        "medium": "🟡 Средний",
        "high": "🔴 Высокий"
    }

    for reminder in reminders[:30]:
        dt = from_utc(reminder["remind_at"], user_id)

        repeat = repeat_label(
            reminder["repeat_type"],
            reminder["repeat_value"],
            reminder["repeat_unit"]
        )

        await message.reply_text(
            f"📝 {reminder['text']}\n\n"
            f"📅 {dt.strftime('%d.%m.%Y в %H:%M')}\n"
            f"⭐ {priorities.get(reminder['priority'], 'Средний')}\n"
            f"🔁 {repeat}\n"
            f"⏰ Статус: "
            f"{'Отправлено' if reminder['sent'] else 'Ожидает'}",
            reply_markup=reminder_keyboard(reminder["id"])
        )


# =====================================================
# 10. СТАТИСТИКА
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


def birthday_in_year(month, day, year):
    try:
        return date(year, month, day)
    except ValueError:
        # 29 февраля в невисокосный год -> 28 февраля
        return date(year, 2, 28)


def next_birthday(month, day, today):
    birthday = birthday_in_year(month, day, today.year)

    if birthday < today:
        birthday = birthday_in_year(month, day, today.year + 1)

    return birthday


def parse_birthday_date(text):
    match = re.fullmatch(r"(\d{1,2})[./](\d{1,2})", text.strip())

    if not match:
        raise ValueError("Неверный формат")

    day = int(match.group(1))
    month = int(match.group(2))

    date(2000, month, day)  # проверка (2000 — високосный)

    return month, day


def days_word(n):
    return plural(n, ("день", "дня", "дней"))


async def birthday_daily_check(context):
    user_id, chat_id = context.job.data

    today = local_now(user_id).date()

    for birthday in get_birthdays(user_id):
        target = next_birthday(
            birthday["month"],
            birthday["day"],
            today
        )

        days_left = (target - today).days

        if days_left not in (7, 3, 1, 0):
            continue

        name = birthday["name"]

        if days_left == 7:
            text = (
                "🎂 СКОРО ДЕНЬ РОЖДЕНИЯ!\n\n"
                f"Через неделю день рождения у: {name}!"
            )

        elif days_left == 3:
            text = (
                "🎉 УЖЕ СОВСЕМ СКОРО!\n\n"
                f"Через 3 дня день рождения у: {name}!"
            )

        elif days_left == 1:
            text = (
                "🎁 НЕ ЗАБУДЬ!\n\n"
                f"Завтра день рождения у: {name}!"
            )

        else:
            text = (
                "🥳 СЕГОДНЯ ДЕНЬ РОЖДЕНИЯ!\n\n"
                f"Не забудь поздравить: {name}!"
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
    today = local_now(user_id).date()

    # Первое сообщение переключает нижнюю клавиатуру на «Назад».
    await message.reply_text(
        "🎂 ДНИ РОЖДЕНИЯ",
        reply_markup=back_keyboard()
    )

    keyboard = [
        [InlineKeyboardButton(
            "➕ Добавить день рождения",
            callback_data="birthday:add"
        )]
    ]

    lines = ["Твой список:\n"]

    for birthday in birthdays[:30]:
        target = next_birthday(
            birthday["month"],
            birthday["day"],
            today
        )

        days_left = (target - today).days

        if days_left == 0:
            left = "сегодня! 🥳"
        else:
            left = f"через {days_left} {days_word(days_left)}"

        lines.append(
            f"🎈 {birthday['name']} — "
            f"{birthday['day']:02d}.{birthday['month']:02d} "
            f"({left})"
        )
keyboard.append([
            InlineKeyboardButton(
                f"🗑 Удалить: {birthday['name'][:25]}",
                callback_data=f"birthday:del:{birthday['id']}"
            )
        ])

    if not birthdays:
        lines.append("Пока нет добавленных дней рождения.")
    else:
        lines.append(
            "\nНапомню за неделю, за 3 дня, за 1 день и в сам день."
        )

    await message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


# =====================================================
# 12. ЕЖЕДНЕВНЫЕ ПРОВЕРКИ (ДНИ РОЖДЕНИЯ)
# =====================================================

def schedule_user_daily_jobs(application, user_id, chat_id):
    queue = application.job_queue

    if queue is None:
        logger.error("JobQueue недоступен")
        return

    name = f"birthdays_{user_id}"

    for job in queue.get_jobs_by_name(name):
        job.schedule_removal()

    tz = get_user_timezone(user_id)

    queue.run_daily(
        birthday_daily_check,
        time=time(hour=9, minute=0, tzinfo=tz),
        data=(user_id, chat_id),
        name=name
    )


def ensure_daily_jobs(application, user_id, chat_id):
    queue = application.job_queue

    if queue is None:
        return

    if not queue.get_jobs_by_name(f"birthdays_{user_id}"):
        schedule_user_daily_jobs(application, user_id, chat_id)


# =====================================================
# 13. ПЛАН ДНЯ
# =====================================================

def parse_plan_lines(text):
    items = []
    errors = []

    for line in text.splitlines():
        line = line.strip()

        if not line:
            continue

        match = PLAN_LINE_RE.match(line)

        if not match:
            errors.append(line)
            continue

        hours = int(match.group(1))
        minutes = int(match.group(2))

        if hours > 23 or minutes > 59:
            errors.append(line)
            continue

        items.append((
            time(hours, minutes),
            match.group(3).strip()[:500]
        ))

    return items, errors


def plan_preview(state):
    items = sorted(state["items"], key=lambda x: x[0])

    lines = [
        f"📅 ПЛАН НА {state['date'].strftime('%d.%m.%Y')}\n"
    ]

    for t, task in items:
        lines.append(f"🕒 {t.strftime('%H:%M')} — {task}")

    lines.append(
        "\nМожно отправить ещё строки или нажать «Сохранить план»."
    )

    return "\n".join(lines)


def plan_instructions(day):
    return (
        f"📅 ПЛАН НА {day.strftime('%d.%m.%Y')}\n\n"
        "Отправь задачи — каждую с новой строки:\n"
        "ЧЧ:ММ задача\n\n"
        "Например:\n"
        "09:00 Зарядка\n"
        "13:30 Обед с Аней\n"
        "19:00 Тренировка\n\n"
        "Можно слать несколькими сообщениями — всё соберётся "
        "в один план. Когда закончишь, нажми «Сохранить план»."
    )


async def show_plan_menu(message):
    await message.reply_text(
        "📅 ПЛАН ДНЯ",
        reply_markup=back_keyboard()
    )

    await message.reply_text(
        "Составь целый план на день в одном сообщении "
        "или посмотри уже созданные задачи.",
        reply_markup=plan_menu_keyboard()
    )


async def show_plan_for_day(message, user_id, day):
    items = []

    for reminder in get_user_reminders(user_id):
        dt = from_utc(reminder["remind_at"], user_id)

        if dt.date() == day:
            items.append((dt, reminder))

    if not items:
        await message.reply_text(
            f"📭 На {day.strftime('%d.%m.%Y')} задач нет."
        )
        return

    lines = [f"📅 ПЛАН НА {day.strftime('%d.%m.%Y')}\n"]

    for dt, reminder in items:
        mark = "✅" if reminder["sent"] else "⏳"
        lines.append(
            f"{mark} {dt.strftime('%H:%M')} — {reminder['text']}"
        )

    await message.reply_text("\n".join(lines))


# =====================================================
# 14. НАСТРОЙКИ
# =====================================================
async def show_settings(message, user_id):
    timezone_name = get_timezone_name(user_id)

    await message.reply_text(
        "⚙️ НАСТРОЙКИ",
        reply_markup=back_keyboard()
    )

    await message.reply_text(
        f"🌍 Текущий часовой пояс:\n"
        f"{timezone_name}\n\n"
        "Все новые задачи и уведомления о днях рождения "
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
# 15. ПОМОЩЬ
# =====================================================

HELP_TEXT = (
    "❓ ПОМОЩЬ\n\n"
    "➕ Добавить задачу\n"
    "Создаёт напоминание. Шаги: название → дата и время → повтор → "
    "приоритет → предупреждение заранее. Можно указать сразу несколько "
    "времён — для каждого будет своё напоминание.\n\n"
    "📋 Мои задачи\n"
    "Список всех активных задач. Под каждой есть кнопки «Выполнено» "
    "и «Удалить».\n\n"
    "📅 План дня\n"
    "Позволяет составить целый план на день одним сообщением "
    "(каждая строка: ЧЧ:ММ задача) и сохранить его разом. Там же можно "
    "посмотреть план на сегодня и завтра.\n\n"
    "🎂 Дни рождения\n"
    "Хранит дни рождения и напоминает за неделю, за 3 дня, за 1 день "
    "и в сам день в 9:00.\n\n"
    "📊 Статистика\n"
    "Сколько задач выполнено, активно и просрочено.\n\n"
    "⚙️ Настройки\n"
    "Смена часового пояса, чтобы напоминания приходили вовремя.\n\n"
    "🔁 Повтор задач\n"
    "Каждый день, неделю, месяц или свой вариант: от 1 часа до раза "
    "в 6 месяцев. Раз в год — для этого есть дни рождения.\n\n"
    "⬅️ Назад\n"
    "Возвращает в главное меню из любой вкладки."
)


# =====================================================
# 16. СОЗДАНИЕ ЗАДАЧ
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
# 17. ОБРАБОТКА ТЕКСТОВ
# =====================================================

async def handle_text(update, context):
    message = update.message
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    text = message.text.strip()
register_user(user_id, chat_id)
    ensure_daily_jobs(context.application, user_id, chat_id)

    # Назад
    if text == BTN_BACK:
        user_states.pop(user_id, None)

        await message.reply_text(
            "Главное меню.",
            reply_markup=MAIN_MENU
        )
        return

    # Главное меню
    if text == BTN_ADD:
        await start_task(message, user_id)
        return

    if text == BTN_TASKS:
        user_states.pop(user_id, None)
        await show_tasks(message, user_id)
        return

    if text == BTN_PLAN:
        user_states.pop(user_id, None)
        await show_plan_menu(message)
        return

    if text == BTN_BIRTHDAYS:
        user_states.pop(user_id, None)
        await show_birthdays(message, user_id)
        return

    if text == BTN_STATS:
        user_states.pop(user_id, None)

        completed, active, overdue = get_statistics(user_id)

        await message.reply_text(
            "📊 ТВОЯ СТАТИСТИКА\n\n"
            f"✅ Выполнено: {completed}\n"
            f"📌 Активных: {active}\n"
            f"⚠️ Просроченных: {overdue}",
            reply_markup=back_keyboard()
        )
        return

    if text == BTN_SETTINGS:
        user_states.pop(user_id, None)
        await show_settings(message, user_id)
        return

    if text == BTN_HELP:
        user_states.pop(user_id, None)

        await message.reply_text(
            HELP_TEXT,
            reply_markup=back_keyboard()
        )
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
            "💡 Можно выбрать несколько времён сразу:\n\n"
            "• на один день:\n"
            "10.12.2026 09:00, 14:00, 20:00\n\n"
            "• на разные дни — с новой строки:\n"
            "10.12.2026 09:00\n"
            "11.12.2026 18:30\n\n"
            f"Твой часовой пояс: {get_timezone_name(user_id)}"
        )
        return

    # Дата и время задачи (можно несколько)
    if step == "task_datetime":
        tz = get_user_timezone(user_id)

        try:
            times = parse_datetimes(text, tz)
        except ValueError as error:
            await message.reply_text(
                f"❌ {error}.\n\n"
                "Формат: ДД.ММ.ГГГГ ЧЧ:ММ\n"
                "Несколько времён: 10.12.2026 09:00, 14:00"
            )
            return

        if len(times) > MAX_TIMES_PER_TASK:
            await message.reply_text(
                f"Слишком много времён. Максимум: {MAX_TIMES_PER_TASK}."
            )
            return

        now = local_now(user_id)
        past = [dt for dt in times if dt <= now]

        if past:
            await message.reply_text(
                "❌ Эти времена уже прошли:\n"
                + format_times(past)
                + "\n\nВведи будущие даты и время."
            )
            return

        state["remind_times"] = times
        state["step"] = "task_repeat"

        await message.reply_text(
            "🔁 Как часто повторять задачу?",
            reply_markup=repeat_keyboard()
        )
        return

    # Свой повтор: число
    if step == "repeat_value":
        unit = state["repeat_unit"]
        limit = MAX_CUSTOM[unit]

        if not text.isdigit() or not 1 <= int(text) <= limit:
            await message.reply_text(
                f"❌ Напиши целое число от 1 до {limit}."
            )
            return
state["repeat_type"] = "custom"
        state["repeat_value"] = int(text)
        state["step"] = "task_priority"

        await message.reply_text(
            f"🔁 {repeat_label('custom', int(text), unit)}\n\n"
            "⭐ Выбери приоритет:",
            reply_markup=priority_keyboard()
        )
        return

    # Имя именинника
    if step == "birthday_name":
        if not text or len(text) > 100:
            await message.reply_text(
                "Имя должно содержать от 1 до 100 символов."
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
            month, day = parse_birthday_date(text)
        except ValueError:
            await message.reply_text(
                "❌ Неверная дата.\n"
                "Формат: ДД.ММ, например 25.12"
            )
            return

        name = state["name"]

        add_birthday(
            user_id,
            chat_id,
            name,
            month,
            day
        )

        user_states.pop(user_id, None)

        today = local_now(user_id).date()
        target = next_birthday(month, day, today)
        days_left = (target - today).days

        if days_left == 0:
            left = "Это сегодня! 🥳"
        else:
            left = (
                f"До него {days_left} {days_word(days_left)}."
            )

        await message.reply_text(
            "🎂 День рождения успешно добавлен!\n\n"
            f"Именинник: {name}\n"
            f"Дата: {day:02d}.{month:02d}\n"
            f"{left}\n\n"
            "Я напомню за неделю, 3 дня, 1 день и в сам день.",
            reply_markup=MAIN_MENU
        )
        return

    # План дня: другая дата
    if step == "plan_date_text":
        today = local_now(user_id).date()

        try:
            if DATE_RE.fullmatch(text):
                day = datetime.strptime(text, "%d.%m.%Y").date()
            else:
                match = re.fullmatch(r"(\d{1,2})\.(\d{1,2})", text)

                if not match:
                    raise ValueError

                day = date(
                    today.year,
                    int(match.group(2)),
                    int(match.group(1))
                )

                if day < today:
                    day = day.replace(year=today.year + 1)

            if day < today:
                raise ValueError

        except ValueError:
            await message.reply_text(
                "❌ Неверная дата.\n"
                "Формат: ДД.ММ.ГГГГ, например 10.12.2026"
            )
            return

        state["date"] = day
        state["items"] = []
        state["step"] = "plan_items"

        await message.reply_text(plan_instructions(day))
        return

    # План дня: задачи
    if step == "plan_items":
        items, errors = parse_plan_lines(text)

        notes = []

        day = state["date"]
        tz = get_user_timezone(user_id)
        now = local_now(user_id)

        accepted = []

        for t, task in items:
            dt = datetime.combine(day, t, tzinfo=tz)

            if dt <= now:
                notes.append(
                    f"⏳ Уже прошло: {t.strftime('%H:%M')} {task}"
                )
            else:
                accepted.append((t, task))

        if len(state["items"]) + len(accepted) > MAX_PLAN_ITEMS:
            await message.reply_text(
                f"Слишком много задач. Максимум: {MAX_PLAN_ITEMS}."
            )
            return

        if errors:
            notes.append(
                "❌ Не понял строки:\n" + "\n".join(errors) +
                "\nФормат: ЧЧ:ММ задача"
            )

        if not accepted:
            await message.reply_text(
                "\n\n".join(notes) if notes else
                "Отправь задачи в формате: ЧЧ:ММ задача"
            )
            return
state["items"].extend(accepted)

        reply = plan_preview(state)

        if notes:
            reply += "\n\n" + "\n\n".join(notes)

        await message.reply_text(
            reply,
            reply_markup=plan_edit_keyboard()
        )
        return


# =====================================================
# 18. INLINE-КНОПКИ
# =====================================================

async def handle_callback(update, context):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    data = query.data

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

    # ---------- План дня ----------

    if data == "plan:new":
        user_states[user_id] = {
            "step": "plan_date",
            "items": []
        }

        await query.edit_message_text(
            "📅 На какой день составляем план?",
            reply_markup=plan_date_keyboard()
        )
        return

    if data in ("plan:today", "plan:tomorrow"):
        state = user_states.get(user_id)

        if not state or state.get("step") != "plan_date":
            return

        day = local_now(user_id).date()

        if data == "plan:tomorrow":
            day += timedelta(days=1)

        state["date"] = day
        state["step"] = "plan_items"

        await query.edit_message_text(plan_instructions(day))
        return

    if data == "plan:other":
        state = user_states.get(user_id)

        if not state or state.get("step") != "plan_date":
            return

        state["step"] = "plan_date_text"

        await query.edit_message_text(
            "📆 Напиши дату плана.\n\n"
            "Формат: ДД.ММ.ГГГГ\n"
            "Например: 10.12.2026"
        )
        return

    if data == "plan:clear":
        state = user_states.get(user_id)

        if not state or state.get("step") != "plan_items":
            return

        state["items"] = []

        await query.edit_message_text(
            plan_instructions(state["date"])
        )
        return

    if data == "plan:save":
        state = user_states.get(user_id)

        if not state or state.get("step") != "plan_items":
            return

        if not state["items"]:
            await query.answer(
                "План пока пустой",
                show_alert=True
            )
            return

        tz = get_user_timezone(user_id)
        now = local_now(user_id)
        day = state["date"]

        saved = []

        for t, task in sorted(state["items"], key=lambda x: x[0]):
            dt = datetime.combine(day, t, tzinfo=tz)

            if dt <= now:
                continue

            reminder_id = add_reminder(
                user_id,
                query.message.chat_id,
                task,
                dt,
                "none",
                "medium",
                0
            )

            schedule_reminder(
                context.application,
                reminder_id
            )

            saved.append((t, task))

        user_states.pop(user_id, None)

        if not saved:
            await query.edit_message_text(
                "❌ Все времена уже прошли, ничего не сохранено."
            )
            return
lines = [
            f"✅ ПЛАН НА {day.strftime('%d.%m.%Y')} СОХРАНЁН!\n"
        ]

        for t, task in saved:
            lines.append(f"🕒 {t.strftime('%H:%M')} — {task}")

        await query.edit_message_text("\n".join(lines))
        return

    if data.startswith("plan:view:"):
        day = local_now(user_id).date()

        if data.endswith("tomorrow"):
            day += timedelta(days=1)

        await show_plan_for_day(query.message, user_id, day)
        return

    # ---------- Повторение ----------

    if data == "repeat:menu":
        state = user_states.get(user_id)

        if not state:
            return

        state["step"] = "task_repeat"

        await query.edit_message_text(
            "🔁 Как часто повторять задачу?",
            reply_markup=repeat_keyboard()
        )
        return

    if data == "repeat:custom":
        state = user_states.get(user_id)

        if not state or state.get("step") != "task_repeat":
            return

        state["step"] = "repeat_unit"

        await query.edit_message_text(
            "✏️ СВОЙ ПОВТОР\n\n"
            "Выбери единицу времени.\n"
            "Минимум — раз в 1 час, максимум — раз в 6 месяцев.\n"
            "(Раз в год — для этого есть дни рождения.)",
            reply_markup=unit_keyboard()
        )
        return

    if data.startswith("repunit:"):
        state = user_states.get(user_id)

        if not state or state.get("step") != "repeat_unit":
            return

        unit = data.split(":")[1]

        if unit not in MAX_CUSTOM:
            return

        state["repeat_unit"] = unit
        state["step"] = "repeat_value"

        extra = ""

        if unit == "hours":
            extra = "\n(До 720 часов — для большего выбери дни.)"

        await query.edit_message_text(
            f"✏️ Как часто повторять?\n\n"
            f"Напиши число от 1 до {MAX_CUSTOM[unit]} "
            f"({UNIT_BUTTONS[unit].lower()}).\n"
            f"Например: 3{extra}"
        )
        return

    if data.startswith("repeat:"):
        state = user_states.get(user_id)

        if not state or state.get("step") != "task_repeat":
            return

        repeat = data.split(":")[1]

        if repeat not in ("none", "daily", "weekly", "monthly"):
            return

        state["repeat_type"] = repeat
        state["repeat_value"] = 0
        state["repeat_unit"] = ""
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

    # Предупреждение и создание задач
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

        times = state["remind_times"]

        for dt in times:
            reminder_id = add_reminder(
                user_id,
                query.message.chat_id,
                state["text"],
                dt,
                state["repeat_type"],
                state["priority"],
                advance,
                state.get("repeat_value", 0),
                state.get("repeat_unit", "")
            )

            schedule_reminder(
                context.application,
                reminder_id
            )

        text = state["text"]
repeat = repeat_label(
            state["repeat_type"],
            state.get("repeat_value", 0),
            state.get("repeat_unit", "")
        )

        user_states.pop(user_id, None)

        await query.edit_message_text(
            "✅ ЗАДАЧА СОЗДАНА!\n\n"
            f"📝 {text}\n"
            f"📅 Время напоминаний ({len(times)}):\n"
            f"{format_times(times)}\n\n"
            f"🔁 Повтор: {repeat}\n"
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

        old_date = datetime.fromisoformat(
            reminder["remind_at"]
        ).astimezone(UTC)

        next_date = calculate_next_date(
            old_date,
            repeat,
            reminder["repeat_value"] or 0,
            reminder["repeat_unit"] or "",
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
                reminder["remind_before_minutes"],
                reminder["repeat_value"] or 0,
                reminder["repeat_unit"] or ""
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
# 19. КОМАНДЫ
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
        "🔁 Повторять задачи (от 1 часа до 6 месяцев)\n"
        "⏰ Напоминать заранее\n"
        "📅 Составлять план дня\n"
        "🎂 Напоминать о днях рождения\n"
        "📊 Вести статистику\n"
        "🌍 Работать с твоим часовым поясом\n\n"
        "Если что-то непонятно — загляни в «❓ Помощь».",
        reply_markup=MAIN_MENU
    )


async def cancel(update, context):
    user_states.pop(
        update.effective_user.id,
        None
    )

    await update.message.reply_text(
        "Главное меню.",
        reply_markup=MAIN_MENU
    )


# =====================================================
# 20. ЗАПУСК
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


if name == "main":
    main()
