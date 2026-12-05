
import os
import sqlite3
import logging
import calendar

from datetime import datetime, timedelta, timezone
from pathlib import Path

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

# =========================================================
# 1. НАСТРОЙКИ
# =========================================================

load_dotenv()

TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
    or os.getenv("TOKEN")
)

DB_PATH = Path(os.getenv("DB_PATH", "reminders.db"))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

states = {}

# =========================================================
# 2. БАЗА ДАННЫХ И МИГРАЦИИ
# =========================================================

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def columns(conn, table):
    return {
        row["name"]
        for row in conn.execute(
            f"PRAGMA table_info({table})"
        ).fetchall()
    }


def init_db():
    with db() as conn:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                utc_offset INTEGER DEFAULT 0,
                digest_enabled INTEGER DEFAULT 0
            )
        """)

        # Миграция старых баз пользователей.
        user_columns = columns(conn, "users")

        if "utc_offset" not in user_columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN utc_offset INTEGER DEFAULT 0"
            )

        if "digest_enabled" not in user_columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN digest_enabled INTEGER DEFAULT 0"
            )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                remind_at TEXT NOT NULL,
                completed INTEGER DEFAULT 0,
                sent INTEGER DEFAULT 0,
                repeat_type TEXT DEFAULT 'none',
                repeat_value INTEGER DEFAULT 0,
                priority TEXT DEFAULT 'medium',
                remind_before INTEGER DEFAULT 0
            )
        """)

        reminder_columns = columns(conn, "reminders")

        migrations = {
            "completed": "INTEGER DEFAULT 0",
            "sent": "INTEGER DEFAULT 0",
            "repeat_type": "TEXT DEFAULT 'none'",
            "repeat_value": "INTEGER DEFAULT 0",
            "priority": "TEXT DEFAULT 'medium'",
            "remind_before": "INTEGER DEFAULT 0",
        }

        for name, definition in migrations.items():
            if name not in reminder_columns:
                conn.execute(
                    f"ALTER TABLE reminders ADD COLUMN {name} {definition}"
                )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS birthdays (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                day INTEGER NOT NULL,
                month INTEGER NOT NULL,
                year INTEGER
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS day_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                plan_date TEXT NOT NULL,
                text TEXT NOT NULL,
                UNIQUE(user_id, plan_date)
            )
        """)

    logger.info("База данных проверена и обновлена.")


# =========================================================
# 3. ПОЛЬЗОВАТЕЛИ И ЧАСОВЫЕ ПОЯСА
# =========================================================

def ensure_user(user_id):
    with db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users(user_id) VALUES (?)",
            (user_id,)
        )


def get_offset(user_id):
    ensure_user(user_id)

    with db() as conn:
        row = conn.execute(
            "SELECT utc_offset FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()

    return int(row["utc_offset"] or 0)


def set_offset(user_id, offset):
    with db() as conn:
        conn.execute("""
            INSERT INTO users(user_id, utc_offset)
            VALUES (?, ?)
            ON CONFLICT(user_id)
            DO UPDATE SET utc_offset=excluded.utc_offset
        """, (user_id, offset))


def local_now(user_id):
    return datetime.now(timezone.utc) + timedelta(
        hours=get_offset(user_id)
    )


def to_utc(local_dt, user_id):
    return (
        local_dt - timedelta(hours=get_offset(user_id))
    ).replace(tzinfo=timezone.utc)


def from_utc(value, user_id):
    dt = datetime.fromisoformat(value)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return (
        dt.astimezone(timezone.utc)
        + timedelta(hours=get_offset(user_id))
    ).replace(tzinfo=None)


def parse_user_datetime(value, user_id):
    dt = datetime.strptime(value, "%d.%m.%Y %H:%M")
    return to_utc(dt, user_id)


def offset_text(user_id):
    offset = get_offset(user_id)
    sign = "+" if offset >= 0 else ""
    return f"UTC{sign}{offset}"


# =========================================================
# 4. КЛАВИАТУРЫ
# =========================================================

MAIN_MENU = ReplyKeyboardMarkup(
    [
        ["➕ Добавить задачу", "📋 Мои задачи"],
        ["🗓 План дня", "🎂 Дни рождения"],
        ["📊 Статистика", "🌍 Часовой пояс"],
        ["❓ Помощь"],
    ],
    resize_keyboard=True
)

BACK = "⬅️ Назад"


def back_keyboard():
    return ReplyKeyboardMarkup(
        [[BACK]],
        resize_keyboard=True
    )


def inline_back(destination="home"):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "⬅️ Назад",
            callback_data=destination
        )
    ]])


def repeat_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Без повтора", callback_data="repeat:none")],
        [InlineKeyboardButton("Каждый день", callback_data="repeat:daily")],
        [InlineKeyboardButton("Каждую неделю", callback_data="repeat:weekly")],
        [InlineKeyboardButton("Каждый месяц", callback_data="repeat:monthly")],
        [InlineKeyboardButton("Свой интервал", callback_data="repeat:custom")],
    ])


def priority_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🟢 Низкий", callback_data="priority:low")],
        [InlineKeyboardButton("🟡 Средний", callback_data="priority:medium")],
        [InlineKeyboardButton("🔴 Высокий", callback_data="priority:high")],
    ])


def advance_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Без предупреждения", callback_data="advance:0")],
        [
            InlineKeyboardButton("5 минут", callback_data="advance:5"),
            InlineKeyboardButton("10 минут", callback_data="advance:10"),
        ],
        [InlineKeyboardButton("30 минут", callback_data="advance:30")],
    ])


def task_keyboard(task_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Выполнено", callback_data=f"done:{task_id}"),
            InlineKeyboardButton("🗑 Удалить", callback_data=f"delete:{task_id}"),
        ]
    ])


# =========================================================
# 5. ЗАДАЧИ
# =========================================================

def add_task(
    user_id,
    chat_id,
    text,
    remind_at,
    repeat_type="none",
    repeat_value=0,
    priority="medium",
    remind_before=0,
):
    with db() as conn:
        cur = conn.execute("""
            INSERT INTO reminders (
                user_id, chat_id, text, remind_at,
                repeat_type, repeat_value,
                priority, remind_before
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            user_id,
            chat_id,
            text,
            remind_at.isoformat(),
            repeat_type,
            repeat_value,
            priority,
            remind_before,
        ))

        return cur.lastrowid


def get_task(task_id):
    with db() as conn:
        return conn.execute(
            "SELECT * FROM reminders WHERE id=?",
            (task_id,)
        ).fetchone()


def get_tasks(user_id):
    with db() as conn:
        return conn.execute("""
            SELECT * FROM reminders
            WHERE user_id=? AND completed=0
            ORDER BY remind_at
        """, (user_id,)).fetchall()


def delete_task(task_id, user_id):
    with db() as conn:
        cur = conn.execute("""
            DELETE FROM reminders
            WHERE id=? AND user_id=?
        """, (task_id, user_id))

        return cur.rowcount > 0


def complete_task(task_id, user_id):
    with db() as conn:
        task = conn.execute("""
            SELECT * FROM reminders
            WHERE id=? AND user_id=? AND completed=0
        """, (task_id, user_id)).fetchone()

        if task is None:
            return None

        conn.execute(
            "UPDATE reminders SET completed=1 WHERE id=?",
            (task_id,)
        )

        return task


def remove_task_jobs(application, task_id):
    if application.job_queue is None:
        return

    for suffix in ("main", "early"):
        name = f"task_{suffix}_{task_id}"

        for job in application.job_queue.get_jobs_by_name(name):
            job.schedule_removal()


# =========================================================
# 6. ПОВТОРЕНИЯ
# =========================================================

def next_repeat_date(task):
    old = datetime.fromisoformat(task["remind_at"])
    repeat_type = task["repeat_type"]

    if repeat_type == "daily":
        return old + timedelta(days=1)

    if repeat_type == "weekly":
        return old + timedelta(weeks=1)

    if repeat_type == "monthly":
        year = old.year
        month = old.month + 1

        if month > 12:
            year += 1
            month = 1

        day = min(
            old.day,
            calendar.monthrange(year, month)[1]
        )

        return old.replace(year=year, month=month, day=day)

    if repeat_type == "custom":
        seconds = int(task["repeat_value"] or 0)

        if seconds >= 3600:
            return old + timedelta(seconds=seconds)

    return None


# =========================================================
# 7. ПЛАНИРОВЩИК
# =========================================================

async def early_notification(context):
    task_id = context.job.data
    task = get_task(task_id)

    if not task or task["completed"] or task["sent"]:
        return

    await context.bot.send_message(
        chat_id=task["chat_id"],
        text=(
            "⏰ Скоро напоминание!\n\n"
            f"Через {task['remind_before']} минут:\n"
            f"📝 {task['text']}"
        )
    )


async def send_notification(context):
    task_id = context.job.data
    task = get_task(task_id)

    if not task or task["completed"] or task["sent"]:
        return

    priorities = {
        "low": "🟢 Низкий",
        "medium": "🟡 Средний",
        "high": "🔴 Высокий",
    }

    try:
        await context.bot.send_message(
            chat_id=task["chat_id"],
            text=(
                "🔔 НАПОМИНАНИЕ!\n\n"
                f"📝 {task['text']}\n"
                f"⭐ Приоритет: {priorities.get(task['priority'], 'Средний')}"
            ),
            reply_markup=task_keyboard(task_id)
        )

        with db() as conn:
            conn.execute(
                "UPDATE reminders SET sent=1 WHERE id=?",
                (task_id,)
            )

    except Exception:
        logger.exception("Ошибка отправки задачи %s", task_id)


def schedule_task(application, task_id):
    task = get_task(task_id)

    if not task or task["completed"] or task["sent"]:
        return

    queue = application.job_queue

    if queue is None:
        logger.error("JobQueue недоступен.")
        return

    remove_task_jobs(application, task_id)

    remind_at = datetime.fromisoformat(task["remind_at"])
    now = datetime.now(timezone.utc)

    if remind_at.tzinfo is None:
        remind_at = remind_at.replace(tzinfo=timezone.utc)

    delay = max(0, (remind_at - now).total_seconds())

    queue.run_once(
        send_notification,
        when=delay,
        data=task_id,
        name=f"task_main_{task_id}"
    )

    advance = int(task["remind_before"] or 0)

    if advance > 0:
        early_at = remind_at - timedelta(minutes=advance)

        if early_at > now:
            queue.run_once(
                early_notification,
                when=(early_at - now).total_seconds(),
                data=task_id,
                name=f"task_early_{task_id}"
            )


async def restore_tasks(application):
    with db() as conn:
        tasks = conn.execute("""
            SELECT id FROM reminders
            WHERE completed=0 AND sent=0
        """).fetchall()

    for task in tasks:
        schedule_task(application, task["id"])

    logger.info("Восстановлено задач: %s", len(tasks))


# =========================================================
# 8. МОИ ЗАДАЧИ
# =========================================================

async def show_tasks(message, user_id):
    tasks = get_tasks(user_id)

    if not tasks:
        await message.reply_text(
            "📭 Активных задач пока нет.",
            reply_markup=MAIN_MENU
        )
        return

    await message.reply_text(
        f"📋 Активных задач: {len(tasks)}",
        reply_markup=MAIN_MENU
    )

    for task in tasks[:30]:
        local_date = from_utc(task["remind_at"], user_id)

        repeats = {
            "none": "Нет",
            "daily": "Каждый день",
            "weekly": "Каждую неделю",
            "monthly": "Каждый месяц",
            "custom": "Свой интервал",
        }

        priorities = {
            "low": "🟢 Низкий",
            "medium": "🟡 Средний",
            "high": "🔴 Высокий",
        }

        await message.reply_text(
            f"📝 {task['text']}\n\n"
            f"📅 {local_date.strftime('%d.%m.%Y %H:%M')}\n"
            f"🔁 Повтор: {repeats.get(task['repeat_type'], 'Нет')}\n"
            f"⭐ Приоритет: {priorities.get(task['priority'], 'Средний')}",
            reply_markup=task_keyboard(task["id"])
        )


# =========================================================
# 9. СТАТИСТИКА
# =========================================================

async def show_statistics(message, user_id):
    with db() as conn:
        completed = conn.execute("""
            SELECT COUNT(*) AS n FROM reminders
            WHERE user_id=? AND completed=1
        """, (user_id,)).fetchone()["n"]

        active = conn.execute("""
            SELECT COUNT(*) AS n FROM reminders
            WHERE user_id=? AND completed=0
        """, (user_id,)).fetchone()["n"]

        overdue = conn.execute("""
            SELECT COUNT(*) AS n FROM reminders
            WHERE user_id=? AND completed=0 AND remind_at<?
        """, (user_id, datetime.now(timezone.utc).isoformat())).fetchone()["n"]

    await message.reply_text(
        "📊 ТВОЯ СТАТИСТИКА\n\n"
        f"✅ Выполнено: {completed}\n"
        f"📌 Активных: {active}\n"
        f"⚠️ Просрочено: {overdue}",
        reply_markup=MAIN_MENU
    )


# =========================================================
# 10. ЧАСОВОЙ ПОЯС
# =========================================================

async def timezone_menu(message, user_id):
    await message.reply_text(
        f"🌍 Твой часовой пояс: {offset_text(user_id)}\n\n"
        "Напиши смещение относительно UTC целым числом.\n\n"
        "Примеры:\n"
        "0 — Лондон зимой\n"
        "1 — Германия зимой\n"
        "2 — Москва\n"
        "3 — Екатеринбург\n"
        "4 — Омск\n"
        "-5 — Нью-Йорк\n\n"
        "Допустимый диапазон: от -12 до +14.\n\n"
        "Важно: при переходе на летнее время смещение нужно изменить вручную.",
        reply_markup=back_keyboard()
    )

    states[user_id] = {"step": "timezone"}


# =========================================================
# 11. ПЛАН ДНЯ
# =========================================================

async def show_day_plan(message, user_id):
    today = local_now(user_id).date().isoformat()

    with db() as conn:
        plan = conn.execute("""
            SELECT text FROM day_plans
            WHERE user_id=? AND plan_date=?
        """, (user_id, today)).fetchone()

    if plan:
        text = (
            f"🗓 ТВОЙ ПЛАН НА {today}\n\n"
            f"{plan['text']}\n\n"
            "Чтобы изменить план, нажми «Изменить план»."
        )
    else:
        text = (
            "🗓 ПЛАН ДНЯ\n\n"
            "Здесь можно записать весь план на день одним сообщением.\n\n"
            "Например:\n"
            "09:00 — Учёба\n"
            "14:00 — Работа\n"
            "17:00 — Домашнее задание\n"
            "20:00 — Отдых"
        )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Изменить план", callback_data="plan_edit")],
        [InlineKeyboardButton("🗑 Очистить план", callback_data="plan_clear")],
    ])

    await message.reply_text(
        text,
        reply_markup=keyboard
    )


# =========================================================
# 12. ДНИ РОЖДЕНИЯ
# =========================================================

def add_birthday(user_id, chat_id, name, day, month, year=None):
    with db() as conn:
        cur = conn.execute("""
            INSERT INTO birthdays(user_id, chat_id, name, day, month, year)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (user_id, chat_id, name, day, month, year))

        return cur.lastrowid


def get_birthdays(user_id):
    with db() as conn:
        return conn.execute("""
            SELECT * FROM birthdays
            WHERE user_id=?
            ORDER BY month, day
        """, (user_id,)).fetchall()


def delete_birthday(birthday_id, user_id):
    with db() as conn:
        cur = conn.execute("""
            DELETE FROM birthdays
            WHERE id=? AND user_id=?
        """, (birthday_id, user_id))

        return cur.rowcount > 0


def next_birthday_date(birthday, user_id):
    today = local_now(user_id).date()

    year = today.year

    if birthday["month"] == 2 and birthday["day"] == 29:
        if not calendar.isleap(year):
            year += 1

    try:
        result = datetime(
            year,
            birthday["month"],
            birthday["day"],
            9,
            0
        ).date()
    except ValueError:
        result = datetime(year, 2, 28, 9, 0).date()

    if result < today:
        year += 1

        if birthday["month"] == 2 and birthday["day"] == 29:
            while not calendar.isleap(year):
                year += 1

        try:
            result = datetime(
                year,
                birthday["month"],
                birthday["day"]
            ).date()
        except ValueError:
            result = datetime(year, 2, 28).date()

    return result


def remove_birthday_jobs(application, birthday_id):
    if application.job_queue is None:
        return

    for job in application.job_queue.get_jobs_by_name(
        f"birthday_{birthday_id}"
    ):
        job.schedule_removal()


async def birthday_notification(context):
    birthday_id = context.job.data

    with db() as conn:
        birthday = conn.execute(
            "SELECT * FROM birthdays WHERE id=?",
            (birthday_id,)
        ).fetchone()

    if not birthday:
        return

    user_id = birthday["user_id"]
    today = local_now(user_id).date()

    birthday_date = next_birthday_date(birthday, user_id)
    days_left = (birthday_date - today).days

    if days_left == 0:
        text = (
            f"🎂 СЕГОДНЯ ДЕНЬ РОЖДЕНИЯ!\n\n"
            f"Не забудь поздравить: {birthday['name']}!"
        )
    else:
        text = (
            f"🎂 Скоро день рождения!\n\n"
            f"{birthday['name']}\n"
            f"Осталось дней: {days_left}"
        )

    await context.bot.send_message(
        chat_id=birthday["chat_id"],
        text=text
    )


def schedule_birthday(application, birthday):
    if application.job_queue is None:
        return

    birthday_id = birthday["id"]
    remove_birthday_jobs(application, birthday_id)

    user_id = birthday["user_id"]
    birthday_date = next_birthday_date(birthday, user_id)

    today = local_now(user_id).date()

    for days in (7, 3, 1, 0):
        target = birthday_date - timedelta(days=days)

        if target < today:
            continue

        local_dt = datetime.combine(
            target,
            datetime.min.time()
        ).replace(hour=9)

        utc_dt = to_utc(local_dt, user_id)
        delay = max(
            0,
            (utc_dt - datetime.now(timezone.utc)).total_seconds()
        )

        application.job_queue.run_once(
            birthday_notification,
            when=delay,
            data=birthday_id,
            name=f"birthday_{birthday_id}"
        )


async def restore_birthdays(application):
    with db() as conn:
        birthdays = conn.execute(
            "SELECT * FROM birthdays"
        ).fetchall()

    for birthday in birthdays:
        schedule_birthday(application, birthday)

    logger.info("Восстановлено дней рождения: %s", len(birthdays))


async def show_birthdays(message, user_id):
    birthdays = get_birthdays(user_id)

    keyboard = [
        [InlineKeyboardButton("➕ Добавить день рождения", callback_data="birthday_add")]
    ]

    for birthday in birthdays:
        keyboard.append([
            InlineKeyboardButton(
                f"🗑 {birthday['name']} — {birthday['day']:02d}.{birthday['month']:02d}",
                callback_data=f"birthday_delete:{birthday['id']}"
            )
        ])

    keyboard.append([
        InlineKeyboardButton("⬅️ Назад", callback_data="home")
    ])

    if birthdays:
        text = "🎂 ТВОИ ДНИ РОЖДЕНИЯ:\n\n"

        for birthday in birthdays:
            date = next_birthday_date(birthday, user_id)

            text += (
                f"🎈 {birthday['name']} — "
                f"{birthday['day']:02d}.{birthday['month']:02d}\n"
                f"До дня рождения: {date.strftime('%d.%m.%Y')}\n\n"
            )
    else:
        text = "🎂 Пока нет добавленных дней рождения."

    await message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


# =========================================================
# 13. ПОМОЩЬ
# =========================================================

async def show_help(message):
    await message.reply_text(
        "❓ ПОМОЩЬ\n\n"
        "➕ Добавить задачу — создать напоминание.\n\n"
        "📋 Мои задачи — посмотреть, выполнить или удалить задачи.\n\n"
        "🗓 План дня — записать весь план на день в одном месте.\n\n"
        "🎂 Дни рождения — хранить даты рождения и получать уведомления за неделю, три дня, один день и в сам день.\n\n"
        "📊 Статистика — посмотреть выполненные, активные и просроченные задачи.\n\n"
        "🌍 Часовой пояс — установить местное время. Напоминания будут приходить по нему.\n\n"
        "Повторения — ежедневные, еженедельные, ежемесячные или свой интервал.\n\n"
        "Предупреждения — уведомления за несколько минут до задачи.",
        reply_markup=MAIN_MENU
    )


# =========================================================
# 14. ГЛАВНОЕ МЕНЮ
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    ensure_user(user_id)
    states.pop(user_id, None)

    await update.message.reply_text(
        "👋 Привет! Я твой личный планировщик.\n\n"
        f"Твой часовой пояс: {offset_text(user_id)}\n\n"
        "Выбери действие:",
        reply_markup=MAIN_MENU
    )


# =========================================================
# 15. СОЗДАНИЕ ЗАДАЧИ
# =========================================================

async def start_task(message, user_id):
    states[user_id] = {"step": "task_text"}

    await message.reply_text(
        "📝 Напиши название задачи:",
        reply_markup=back_keyboard()
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    user_id = update.effective_user.id
    text = message.text.strip()

    ensure_user(user_id)

    if text == BACK:
        states.pop(user_id, None)

        await message.reply_text(
            "🏠 Главное меню:",
            reply_markup=MAIN_MENU
        )
        return

    if text == "➕ Добавить задачу":
        await start_task(message, user_id)
        return

    if text == "📋 Мои задачи":
        states.pop(user_id, None)
        await show_tasks(message, user_id)
        return

    if text == "🗓 План дня":
        states.pop(user_id, None)
        await show_day_plan(message, user_id)
        return

    if text == "🎂 Дни рождения":
        states.pop(user_id, None)
        await show_birthdays(message, user_id)
        return

    if text == "📊 Статистика":
        states.pop(user_id, None)
        await show_statistics(message, user_id)
        return

    if text == "🌍 Часовой пояс":
        await timezone_menu(message, user_id)
        return

    if text == "❓ Помощь":
        states.pop(user_id, None)
        await show_help(message)
        return

    state = states.get(user_id)

    if not state:
        await message.reply_text(
            "Выбери действие в главном меню.",
            reply_markup=MAIN_MENU
        )
        return

    step = state["step"]

    if step == "timezone":
        try:
            offset = int(text)

            if not -12 <= offset <= 14:
                raise ValueError

            set_offset(user_id, offset)

            states.pop(user_id, None)

            # Перепланируем задачи с новым часовым поясом.
            # Время хранения задач остаётся в UTC.
            await message.reply_text(
                f"✅ Часовой пояс установлен: {offset_text(user_id)}",
                reply_markup=MAIN_MENU
            )

        except ValueError:
            await message.reply_text(
                "Введи целое число от -12 до +14."
            )

        return

    if step == "task_text":
        if not text or len(text) > 500:
            await message.reply_text(
                "Название должно содержать от 1 до 500 символов."
            )
            return

        state["text"] = text
        state["step"] = "task_date"

        await message.reply_text(
            "📅 Введи дату и время по своему часовому поясу.\n\n"
            "Формат: ДД.ММ.ГГГГ ЧЧ:ММ\n"
            "Например: 10.12.2026 18:30"
        )
        return

    if step == "task_date":
        try:
            dt = parse_user_datetime(text, user_id)

            if dt <= datetime.now(timezone.utc):
                raise ValueError

            state["remind_at"] = dt
            state["step"] = "repeat"

            await message.reply_text(
                "🔁 Выбери повторение:",
                reply_markup=repeat_keyboard()
            )

        except ValueError:
            await message.reply_text(
                "Неверная дата или время уже прошло.\n"
                "Формат: ДД.ММ.ГГГГ ЧЧ:ММ"
            )

        return

    if step == "custom_repeat":
        try:
            hours = float(text.replace(",", "."))

            if not 1 <= hours <= 8760:
                raise ValueError

            state["repeat_type"] = "custom"
            state["repeat_value"] = int(hours * 3600)
            state["step"] = "priority"

            await message.reply_text(
                "Интервал сохранён.\n\nВыбери приоритет:",
                reply_markup=priority_keyboard()
            )

        except ValueError:
            await message.reply_text(
                "Введи число часов от 1 до 8760.\n"
                "Например: 24, 36 или 168."
            )

        return

    if step == "birthday_name":
        state["name"] = text
        state["step"] = "birthday_date"

        await message.reply_text(
            "📅 Введи дату рождения в формате ДД.ММ.ГГГГ.\n"
            "Например: 15.08.2010"
        )
        return

    if step == "birthday_date":
        try:
            birthday_date = datetime.strptime(text, "%d.%m.%Y")

            add_birthday(
                user_id,
                message.chat_id,
                state["name"],
                birthday_date.day,
                birthday_date.month,
                birthday_date.year
            )

            states.pop(user_id, None)

            await message.reply_text(
                "🎂 День рождения добавлен!\n"
                "Напомню за 7, 3 и 1 день, а также в сам день.",
                reply_markup=MAIN_MENU
            )

            with db() as conn:
                birthday = conn.execute(
                    "SELECT * FROM birthdays WHERE user_id=? ORDER BY id DESC LIMIT 1",
                    (user_id,)
                ).fetchone()

            schedule_birthday(context.application, birthday)

        except ValueError:
            await message.reply_text(
                "Неверная дата. Используй формат ДД.ММ.ГГГГ."
            )

        return

    if step == "day_plan":
        today = local_now(user_id).date().isoformat()

        with db() as conn:
            conn.execute("""
                INSERT INTO day_plans(user_id, plan_date, text)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id, plan_date)
                DO UPDATE SET text=excluded.text
            """, (user_id, today, text))

        states.pop(user_id, None)

        await message.reply_text(
            "✅ План дня сохранён!",
            reply_markup=MAIN_MENU
        )

        return


# =========================================================
# 16. INLINE-КНОПКИ
# =========================================================

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    data = query.data

    if data == "home":
        states.pop(user_id, None)

        await query.edit_message_text("🏠 Главное меню.")

        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text="Выбери действие:",
            reply_markup=MAIN_MENU
        )
        return

    if data == "plan_edit":
        states[user_id] = {"step": "day_plan"}

        await query.message.reply_text(
            "🗓 Напиши весь свой план на сегодня:",
            reply_markup=back_keyboard()
        )
        return

    if data == "plan_clear":
        today = local_now(user_id).date().isoformat()

        with db() as conn:
            conn.execute(
                "DELETE FROM day_plans WHERE user_id=? AND plan_date=?",
                (user_id, today)
            )

        await query.edit_message_text(
            "🗑 План дня очищен.",
            reply_markup=inline_back()
        )
        return

    if data == "birthday_add":
        states[user_id] = {"step": "birthday_name"}

        await query.message.reply_text(
            "🎂 Напиши имя человека:",
            reply_markup=back_keyboard()
        )
        return

    if data.startswith("birthday_delete:"):
        birthday_id = int(data.split(":")[1])

        deleted = delete_birthday(birthday_id, user_id)
        remove_birthday_jobs(context.application, birthday_id)

        await query.edit_message_text(
            "🗑 День рождения удалён."
            if deleted else "День рождения уже отсутствует.",
            reply_markup=inline_back()
        )
        return

    if data.startswith("repeat:"):
        state = states.get(user_id)

        if not state:
            return

        repeat = data.split(":")[1]

        if repeat == "custom":
            state["step"] = "custom_repeat"

            await query.message.reply_text(
                "🔁 Введи интервал в часах.\n\n"
                "Минимум: 1 час.\n"
                "Максимум: 8760 часов (1 год).\n\n"
                "Например: 24 — раз в сутки.",
                reply_markup=back_keyboard()
            )
            return

        state["repeat_type"] = repeat
        state["repeat_value"] = 0
        state["step"] = "priority"

        await query.edit_message_text(
            "⭐ Выбери приоритет:",
            reply_markup=priority_keyboard()
        )
        return

    if data.startswith("priority:"):
        state = states.get(user_id)

        if not state:
            return

        state["priority"] = data.split(":")[1]
        state["step"] = "advance"

        await query.edit_message_text(
            "⏰ Напомнить заранее?",
            reply_markup=advance_keyboard()
        )
        return

    if data.startswith("advance:"):
        state = states.get(user_id)

        if not state:
            return

        advance = int(data.split(":")[1])

        task_id = add_task(
            user_id,
            query.message.chat_id,
            state["text"],
            state["remind_at"],
            state["repeat_type"],
            state["repeat_value"],
            state["priority"],
            advance
        )

        schedule_task(context.application, task_id)

        states.pop(user_id, None)

        await query.edit_message_text(
            "✅ ЗАДАЧА СОЗДАНА!\n\n"
            f"📝 {state['text']}\n"
            f"📅 {from_utc(state['remind_at'].isoformat(), user_id).strftime('%d.%m.%Y %H:%M')}\n"
            f"🌍 {offset_text(user_id)}\n"
            f"🔁 Повтор: {state['repeat_type']}\n"
            f"⏰ Предупреждение: {advance} минут"
        )
        return

    if data.startswith("done:"):
        task_id = int(data.split(":")[1])

        task = complete_task(task_id, user_id)

        if not task:
            await query.edit_message_text(
                "Задача уже выполнена или удалена."
            )
            return

        remove_task_jobs(context.application, task_id)

        next_date = next_repeat_date(task)
        next_text = ""

        if next_date:
            next_id = add_task(
                task["user_id"],
                task["chat_id"],
                task["text"],
                next_date,
                task["repeat_type"],
                task["repeat_value"],
                task["priority"],
                task["remind_before"]
            )

            schedule_task(context.application, next_id)

            local_date = from_utc(
                next_date.isoformat(),
                user_id
            )

            next_text = (
                "\n\n🔁 Следующее повторение:\n"
                f"{local_date.strftime('%d.%m.%Y %H:%M')}"
            )

        await query.edit_message_text(
            "✅ Задача выполнена!" + next_text
        )
        return

    if data.startswith("delete:"):
        task_id = int(data.split(":")[1])

        deleted = delete_task(task_id, user_id)

        if deleted:
            remove_task_jobs(context.application, task_id)

        await query.edit_message_text(
            "🗑 Задача удалена."
            if deleted else "Задача уже удалена."
        )
        return


# =========================================================
# 17. ЗАПУСК
# =========================================================

async def post_init(application):
    init_db()

    await restore_tasks(application)
    await restore_birthdays(application)

    logger.info("Бот успешно запущен.")


def main():
    if not TOKEN:
        raise RuntimeError(
            "Не найден BOT_TOKEN в переменных окружения FadeHost."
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
        CommandHandler("cancel", start)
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
