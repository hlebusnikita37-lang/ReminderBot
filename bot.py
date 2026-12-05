
import os
import json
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

DB_PATH = os.getenv("DB_PATH", "reminders.db")

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)

BACK = "⬅️ Назад"

MAIN_MENU = ReplyKeyboardMarkup(
    [
        ["➕ Добавить задачу", "📋 Мои задачи"],
        ["🎂 Дни рождения", "📅 План дня"],
        ["📊 Статистика", "🌍 Часовой пояс"],
        ["❓ Помощь"],
    ],
    resize_keyboard=True,
)

# =========================================================
# 2. БАЗА ДАННЫХ
# =========================================================

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            chat_id INTEGER NOT NULL,
            utc_offset REAL DEFAULT 5
        )
    """)

    cur.execute("""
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
            repeat_minutes INTEGER DEFAULT 0
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS birthdays (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            month INTEGER NOT NULL,
            day INTEGER NOT NULL,
            year INTEGER DEFAULT 0,
            last_sent_year INTEGER DEFAULT 0
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS day_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            plan_date TEXT NOT NULL,
            plan_text TEXT NOT NULL,
            remind_at TEXT NOT NULL,
            sent INTEGER DEFAULT 0
        )
    """)

    # Миграция старой базы
    columns = {
        row["name"]
        for row in cur.execute(
            "PRAGMA table_info(reminders)"
        ).fetchall()
    }

    migrations = {
        "completed": "INTEGER DEFAULT 0",
        "repeat_type": "TEXT DEFAULT 'none'",
        "priority": "TEXT DEFAULT 'medium'",
        "remind_before_minutes": "INTEGER DEFAULT 0",
        "repeat_minutes": "INTEGER DEFAULT 0",
    }

    for name, definition in migrations.items():
        if name not in columns:
            cur.execute(
                f"ALTER TABLE reminders ADD COLUMN {name} {definition}"
            )

    conn.commit()
    conn.close()


# =========================================================
# 3. ЧАСОВЫЕ ПОЯСА
# =========================================================

def get_offset(user_id):
    conn = db()

    row = conn.execute(
        "SELECT utc_offset FROM users WHERE user_id = ?",
        (user_id,),
    ).fetchone()

    conn.close()

    return float(row["utc_offset"]) if row else 5.0


def set_offset(user_id, chat_id, offset):
    conn = db()

    conn.execute("""
        INSERT INTO users (user_id, chat_id, utc_offset)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id)
        DO UPDATE SET
            utc_offset = excluded.utc_offset,
            chat_id = excluded.chat_id
    """, (user_id, chat_id, offset))

    conn.commit()
    conn.close()


def local_now(user_id):
    return datetime.now(timezone.utc) + timedelta(
        hours=get_offset(user_id)
    )


def local_to_utc(user_id, dt):
    return (
        dt - timedelta(hours=get_offset(user_id))
    ).replace(tzinfo=timezone.utc)


def utc_to_local(user_id, dt):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return (
        dt.astimezone(timezone.utc)
        + timedelta(hours=get_offset(user_id))
    ).replace(tzinfo=None)


def parse_date(value):
    return datetime.fromisoformat(value)


# =========================================================
# 4. РАБОТА С ЗАДАЧАМИ
# =========================================================

def add_task(
    user_id,
    chat_id,
    text,
    remind_at,
    repeat_type,
    priority,
    advance,
    repeat_minutes=0,
):
    conn = db()

    cur = conn.execute("""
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
            repeat_minutes
        )
        VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?, ?)
    """, (
        user_id,
        chat_id,
        text,
        remind_at.isoformat(),
        repeat_type,
        priority,
        advance,
        repeat_minutes,
    ))

    task_id = cur.lastrowid

    conn.commit()
    conn.close()

    return task_id


def get_task(task_id):
    conn = db()

    result = conn.execute(
        "SELECT * FROM reminders WHERE id = ?",
        (task_id,),
    ).fetchone()

    conn.close()

    return result


def get_tasks(user_id):
    conn = db()

    result = conn.execute("""
        SELECT * FROM reminders
        WHERE user_id = ? AND completed = 0
        ORDER BY remind_at
    """, (user_id,)).fetchall()

    conn.close()

    return result


def delete_task(task_id, user_id):
    conn = db()

    cur = conn.execute("""
        DELETE FROM reminders
        WHERE id = ? AND user_id = ?
    """, (task_id, user_id))

    deleted = cur.rowcount > 0

    conn.commit()
    conn.close()

    return deleted


def finish_task(task_id, user_id):
    conn = db()

    task = conn.execute("""
        SELECT * FROM reminders
        WHERE id = ? AND user_id = ? AND completed = 0
    """, (task_id, user_id)).fetchone()

    if not task:
        conn.close()
        return None

    conn.execute(
        "UPDATE reminders SET completed = 1 WHERE id = ?",
        (task_id,),
    )

    conn.commit()
    conn.close()

    return task


# =========================================================
# 5. ПОВТОРЯЮЩИЕСЯ ЗАДАЧИ
# =========================================================

def add_month(dt):
    year = dt.year
    month = dt.month + 1

    if month > 12:
        month = 1
        year += 1

    day = min(
        dt.day,
        calendar.monthrange(year, month)[1],
    )

    return dt.replace(
        year=year,
        month=month,
        day=day,
    )


def next_repeat(task):
    user_id = task["user_id"]

    old = utc_to_local(
        user_id,
        parse_date(task["remind_at"]),
    )

    repeat_type = task["repeat_type"]

    if repeat_type == "daily":
        new = old + timedelta(days=1)

    elif repeat_type == "weekly":
        new = old + timedelta(weeks=1)

    elif repeat_type == "monthly":
        new = add_month(old)

    elif repeat_type == "custom":
        minutes = task["repeat_minutes"]

        if not minutes:
            return None

        new = old + timedelta(minutes=minutes)

    else:
        return None

    now = local_now(user_id)

    attempts = 0

    while new <= now and attempts < 5000:
        if repeat_type == "daily":
            new += timedelta(days=1)

        elif repeat_type == "weekly":
            new += timedelta(weeks=1)

        elif repeat_type == "monthly":
            new = add_month(new)

        elif repeat_type == "custom":
            new += timedelta(
                minutes=task["repeat_minutes"]
            )

        attempts += 1

    return new


# =========================================================
# 6. ДНИ РОЖДЕНИЯ
# =========================================================

def add_birthday(
    user_id,
    chat_id,
    name,
    month,
    day,
    year=0,
):
    conn = db()

    cur = conn.execute("""
        INSERT INTO birthdays (
            user_id,
            chat_id,
            name,
            month,
            day,
            year
        )
        VALUES (?, ?, ?, ?, ?, ?)
    """, (
        user_id,
        chat_id,
        name,
        month,
        day,
        year,
    ))

    birthday_id = cur.lastrowid

    conn.commit()
    conn.close()

    return birthday_id


def get_birthdays(user_id):
    conn = db()

    result = conn.execute("""
        SELECT * FROM birthdays
        WHERE user_id = ?
        ORDER BY month, day
    """, (user_id,)).fetchall()

    conn.close()

    return result


def delete_birthday(birthday_id, user_id):
    conn = db()

    cur = conn.execute("""
        DELETE FROM birthdays
        WHERE id = ? AND user_id = ?
    """, (birthday_id, user_id))

    deleted = cur.rowcount > 0

    conn.commit()
    conn.close()

    return deleted


# =========================================================
# 7. ПЛАН ДНЯ
# =========================================================

def save_plan(user_id, chat_id, plan_date, plan_text, remind_at):
    conn = db()

    cur = conn.execute("""
        INSERT INTO day_plans (
            user_id,
            chat_id,
            plan_date,
            plan_text,
            remind_at,
            sent
        )
        VALUES (?, ?, ?, ?, ?, 0)
    """, (
        user_id,
        chat_id,
        plan_date,
        plan_text,
        remind_at.isoformat(),
    ))

    plan_id = cur.lastrowid

    conn.commit()
    conn.close()

    return plan_id


def get_plans(user_id):
    conn = db()

    result = conn.execute("""
        SELECT * FROM day_plans
        WHERE user_id = ?
        ORDER BY plan_date
    """, (user_id,)).fetchall()

    conn.close()

    return result


def delete_plan(plan_id, user_id):
    conn = db()

    cur = conn.execute("""
        DELETE FROM day_plans
        WHERE id = ? AND user_id = ?
    """, (plan_id, user_id))

    deleted = cur.rowcount > 0

    conn.commit()
    conn.close()

    return deleted


# =========================================================
# 8. КЛАВИАТУРЫ
# =========================================================

def back_keyboard():
    return ReplyKeyboardMarkup(
        [[BACK]],
        resize_keyboard=True,
    )


def inline_back():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="home",
            )
        ]
    ])


def repeat_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "Без повтора",
            callback_data="repeat:none",
        )],
        [InlineKeyboardButton(
            "Каждый день",
            callback_data="repeat:daily",
        )],
        [InlineKeyboardButton(
            "Каждую неделю",
            callback_data="repeat:weekly",
        )],
        [InlineKeyboardButton(
            "Каждый месяц",
            callback_data="repeat:monthly",
        )],
        [InlineKeyboardButton(
            "⚙️ Свой вариант",
            callback_data="repeat:custom",
        )],
    ])


def priority_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "🟢 Низкий",
            callback_data="priority:low",
        )],
        [InlineKeyboardButton(
            "🟡 Средний",
            callback_data="priority:medium",
        )],
        [InlineKeyboardButton(
            "🔴 Высокий",
            callback_data="priority:high",
        )],
    ])


def advance_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "Без предупреждения",
            callback_data="advance:0",
        )],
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
        [InlineKeyboardButton(
            "За 30 минут",
            callback_data="advance:30",
        )],
    ])


def task_keyboard(task_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ Выполнено",
                callback_data=f"done:{task_id}",
            ),
            InlineKeyboardButton(
                "🗑 Удалить",
                callback_data=f"delete:{task_id}",
            ),
        ]
    ])


# =========================================================
# 9. ПЛАНИРОВЩИК
# =========================================================

def remove_jobs(application, prefix, item_id):
    queue = application.job_queue

    if queue is None:
        return

    for job in queue.get_jobs_by_name(
        f"{prefix}_{item_id}"
    ):
        job.schedule_removal()


def schedule_at(application, callback, item_id, dt, name):
    queue = application.job_queue

    if queue is None:
        logger.error("JobQueue недоступен")
        return

    run_at = dt

    if run_at.tzinfo is None:
        run_at = run_at.replace(tzinfo=timezone.utc)

    seconds = max(
        0,
        (run_at - datetime.now(timezone.utc)).total_seconds(),
    )

    queue.run_once(
        callback,
        when=seconds,
        data=item_id,
        name=f"{name}_{item_id}",
    )


def schedule_task(application, task_id):
    task = get_task(task_id)

    if not task:
        return

    if task["completed"] or task["sent"]:
        return

    remove_jobs(application, "task_main", task_id)
    remove_jobs(application, "task_early", task_id)

    remind_at = local_to_utc(
        task["user_id"],
        parse_date(task["remind_at"]),
    )

    schedule_at(
        application,
        send_task,
        task_id,
        remind_at,
        "task_main",
    )

    advance = task["remind_before_minutes"]

    if advance:
        early_at = remind_at - timedelta(minutes=advance)

        if early_at > datetime.now(timezone.utc):
            schedule_at(
                application,
                send_early,
                task_id,
                early_at,
                "task_early",
            )


async def send_early(context):
    task_id = context.job.data
    task = get_task(task_id)

    if not task or task["completed"] or task["sent"]:
        return

    try:
        await context.bot.send_message(
            chat_id=task["chat_id"],
            text=(
                "⏰ Скоро напоминание!\n\n"
                f"Через {task['remind_before_minutes']} минут:\n"
                f"📝 {task['text']}"
            ),
        )

    except Exception:
        logger.exception("Ошибка предварительного уведомления")


async def send_task(context):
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
            reply_markup=task_keyboard(task_id),
        )

        conn = db()

        conn.execute(
            "UPDATE reminders SET sent = 1 WHERE id = ?",
            (task_id,),
        )

        conn.commit()
        conn.close()

    except Exception:
        logger.exception("Ошибка отправки задачи")


def schedule_plan(application, plan_id):
    conn = db()

    plan = conn.execute(
        "SELECT * FROM day_plans WHERE id = ?",
        (plan_id,),
    ).fetchone()

    conn.close()

    if not plan or plan["sent"]:
        return

    dt = local_to_utc(
        plan["user_id"],
        parse_date(plan["remind_at"]),
    )

    schedule_at(
        application,
        send_plan,
        plan_id,
        dt,
        "plan",
    )


async def send_plan(context):
    plan_id = context.job.data

    conn = db()

    plan = conn.execute(
        "SELECT * FROM day_plans WHERE id = ?",
        (plan_id,),
    ).fetchone()

    conn.close()

    if not plan or plan["sent"]:
        return

    try:
        await context.bot.send_message(
            chat_id=plan["chat_id"],
            text=(
                "📅 ТВОЙ ПЛАН ДНЯ!\n\n"
                f"Дата: {plan['plan_date']}\n\n"
                f"{plan['plan_text']}"
            ),
        )

        conn = db()

        conn.execute(
            "UPDATE day_plans SET sent = 1 WHERE id = ?",
            (plan_id,),
        )

        conn.commit()
        conn.close()

    except Exception:
        logger.exception("Ошибка отправки плана")


# =========================================================
# 10. ДНИ РОЖДЕНИЯ: ПРОВЕРКА
# =========================================================

def birthday_date(year, month, day):
    if month == 2 and day == 29:
        if calendar.isleap(year):
            return datetime(year, 2, 29)

        return datetime(year, 2, 28)

    return datetime(year, month, day)


async def check_birthdays(context):
    conn = db()

    birthdays = conn.execute(
        "SELECT * FROM birthdays"
    ).fetchall()

    conn.close()

    for birthday in birthdays:
        user_id = birthday["user_id"]
        now = local_now(user_id)

        today = now.date()

        if (today.month, today.day) != (
            birthday["month"],
            birthday["day"],
        ):
            continue

        if birthday["last_sent_year"] == today.year:
            continue

        age_text = ""

        if birthday["year"]:
            age = today.year - birthday["year"]

            age_text = f"\n🎉 Сегодня исполняется {age} лет!"

        try:
            await context.bot.send_message(
                chat_id=birthday["chat_id"],
                text=(
                    "🎂 СЕГОДНЯ ДЕНЬ РОЖДЕНИЯ!\n\n"
                    f"🎈 Поздравь: {birthday['name']}\n"
                    f"🎁 Не забудь поздравить!"
                    f"{age_text}"
                ),
            )

            conn = db()

            conn.execute("""
                UPDATE birthdays
                SET last_sent_year = ?
                WHERE id = ?
            """, (today.year, birthday["id"]))

            conn.commit()
            conn.close()

        except Exception:
            logger.exception("Ошибка поздравления")


# =========================================================
# 11. ВОССТАНОВЛЕНИЕ ЗАДАЧ
# =========================================================

async def restore_jobs(application):
    conn = db()

    tasks = conn.execute("""
        SELECT id FROM reminders
        WHERE completed = 0 AND sent = 0
    """).fetchall()

    plans = conn.execute("""
        SELECT id FROM day_plans
        WHERE sent = 0
    """).fetchall()

    conn.close()

    for task in tasks:
        schedule_task(application, task["id"])

    for plan in plans:
        schedule_plan(application, plan["id"])

    logger.info(
        "Восстановлено задач: %s, планов: %s",
        len(tasks),
        len(plans),
    )


# =========================================================
# 12. МОИ ЗАДАЧИ
# =========================================================

def format_task(task):
    user_id = task["user_id"]

    dt = utc_to_local(
        user_id,
        parse_date(task["remind_at"]),
    )

    repeat_names = {
        "none": "Без повтора",
        "daily": "Каждый день",
        "weekly": "Каждую неделю",
        "monthly": "Каждый месяц",
        "custom": f"Каждые {task['repeat_minutes']} минут",
    }

    priority_names = {
        "low": "🟢 Низкий",
        "medium": "🟡 Средний",
        "high": "🔴 Высокий",
    }

    return (
        f"📝 {task['text']}\n\n"
        f"📅 {dt.strftime('%d.%m.%Y')}\n"
        f"🕒 {dt.strftime('%H:%M')}\n"
        f"⭐ Приоритет: {priority_names.get(task['priority'], 'Средний')}\n"
        f"🔁 Повтор: {repeat_names.get(task['repeat_type'], 'Нет')}"
    )


async def show_tasks(message, user_id):
    tasks = get_tasks(user_id)

    if not tasks:
        await message.reply_text(
            "📭 Активных задач пока нет.",
            reply_markup=MAIN_MENU,
        )
        return

    await message.reply_text(
        f"📋 Твои задачи: {len(tasks)}",
        reply_markup=MAIN_MENU,
    )

    for task in tasks[:30]:
        await message.reply_text(
            format_task(task),
            reply_markup=task_keyboard(task["id"]),
        )


# =========================================================
# 13. СТАТИСТИКА
# =========================================================

def statistics(user_id):
    conn = db()

    completed = conn.execute("""
        SELECT COUNT(*) AS total FROM reminders
        WHERE user_id = ? AND completed = 1
    """, (user_id,)).fetchone()["total"]

    active = conn.execute("""
        SELECT COUNT(*) AS total FROM reminders
        WHERE user_id = ? AND completed = 0
    """, (user_id,)).fetchone()["total"]

    overdue = 0

    for task in get_tasks(user_id):
        dt = local_to_utc(
            user_id,
            parse_date(task["remind_at"]),
        )

        if dt < datetime.now(timezone.utc):
            overdue += 1

    conn.close()

    return completed, active, overdue


# =========================================================
# 14. ПОМОЩЬ
# =========================================================

HELP_TEXT = """
❓ ПОМОЩЬ ПО БОТУ

➕ Добавить задачу
Создавай напоминания о важных делах.
Можно выбрать дату, время, повторение,
приоритет и предупреждение заранее.

📋 Мои задачи
Здесь отображаются активные задачи.
Можно отметить их выполненными или удалить.

🎂 Дни рождения
Сохраняй дни рождения друзей и близких.
Бот будет поздравлять тебя каждый год.

📅 План дня
Создавай целый план на день одним сообщением.
Не нужно добавлять каждое дело отдельно.

📊 Статистика
Показывает выполненные, активные
и просроченные задачи.

🌍 Часовой пояс
Установи своё время относительно UTC.
Напоминания будут приходить по твоему времени.

🔁 Повторение
Можно выбрать ежедневное, еженедельное,
ежемесячное или собственное повторение.

⏰ Предупреждение
Можно получить уведомление за 5, 10
или 30 минут до задачи.

Все настройки сохраняются в базе данных.
"""


# =========================================================
# 15. СОЗДАНИЕ ЗАДАЧИ
# =========================================================

async def begin_task(message, user_id):
    context_state = {
        "step": "task_text",
    }

    message_text = (
        "📝 Напиши название задачи:"
    )

    # Состояние хранится в user_data обработчика.
    return message_text


# =========================================================
# 16. ОБРАБОТКА ТЕКСТА
# =========================================================

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message

    if not message or not message.text:
        return

    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    text = message.text.strip()

    state = context.user_data.get("state")

    # НАЗАД
    if text == BACK:
        context.user_data.clear()

        await message.reply_text(
            "🏠 Главное меню",
            reply_markup=MAIN_MENU,
        )
        return

    # ГЛАВНОЕ МЕНЮ
    if text == "➕ Добавить задачу":
        context.user_data.clear()
        context.user_data["state"] = "task_text"

        await message.reply_text(
            "📝 Напиши название задачи:",
            reply_markup=back_keyboard(),
        )
        return

    if text == "📋 Мои задачи":
        context.user_data.clear()
        await show_tasks(message, user_id)
        return

    if text == "🎂 Дни рождения":
        context.user_data.clear()

        await show_birthdays(message, user_id)
        return

    if text == "📅 План дня":
        context.user_data.clear()

        await message.reply_text(
            "📅 ПЛАН ДНЯ\n\n"
            "Напиши дату, для которой создаём план.\n\n"
            "Формат: ДД.ММ.ГГГГ",
            reply_markup=back_keyboard(),
        )

        context.user_data["state"] = "plan_date"
        return

    if text == "📊 Статистика":
        context.user_data.clear()

        completed, active, overdue = statistics(user_id)

        await message.reply_text(
            "📊 ТВОЯ СТАТИСТИКА\n\n"
            f"✅ Выполнено: {completed}\n"
            f"📌 Активных: {active}\n"
            f"⚠️ Просроченных: {overdue}",
            reply_markup=MAIN_MENU,
        )
        return

    if text == "🌍 Часовой пояс":
        context.user_data.clear()

        offset = get_offset(user_id)

        sign = "+" if offset >= 0 else ""

        await message.reply_text(
            "🌍 НАСТРОЙКА ЧАСОВОГО ПОЯСА\n\n"
            f"Текущее смещение: UTC{sign}{offset:g}\n\n"
            "Введи своё смещение относительно UTC.\n\n"
            "Примеры:\n"
            "Москва: +3\n"
            "Екатеринбург: +5\n"
            "Калининград: +2\n"
            "Берлин зимой: +1\n"
            "Берлин летом: +2\n\n"
            "Можно использовать дробные значения, например +5.5.",
            reply_markup=back_keyboard(),
        )

        context.user_data["state"] = "timezone"
        return

    if text == "❓ Помощь":
        context.user_data.clear()

        await message.reply_text(
            HELP_TEXT,
            reply_markup=MAIN_MENU,
        )
        return

    # ЧАСОВОЙ ПОЯС
    if state == "timezone":
        try:
            offset = float(text.replace(",", "."))

            if not -12 <= offset <= 14:
                raise ValueError

            set_offset(user_id, chat_id, offset)

            context.user_data.clear()

            sign = "+" if offset >= 0 else ""

            await message.reply_text(
                f"✅ Часовой пояс установлен: UTC{sign}{offset:g}\n\n"
                f"Твоё местное время: "
                f"{local_now(user_id).strftime('%H:%M')}",
                reply_markup=MAIN_MENU,
            )

        except ValueError:
            await message.reply_text(
                "❌ Введи число от -12 до +14.\n"
                "Например: +5"
            )

        return

    # СОЗДАНИЕ ЗАДАЧИ
    if state == "task_text":
        if not text or len(text) > 500:
            await message.reply_text(
                "Название должно содержать от 1 до 500 символов."
            )
            return

        context.user_data["task_text"] = text
        context.user_data["state"] = "task_datetime"

        await message.reply_text(
            "📅 Введи дату и время.\n\n"
            "Формат: ДД.ММ.ГГГГ ЧЧ:ММ\n\n"
            "Можно выбрать несколько времён.\n"
            "Разделяй их точкой с запятой.\n\n"
            "Пример:\n"
            "10.12.2026 10:00; 10.12.2026 18:00"
        )
        return

    if state == "task_datetime":
        try:
            values = [
                x.strip()
                for x in text.split(";")
                if x.strip()
            ]

            dates = [
                datetime.strptime(
                    x,
                    "%d.%m.%Y %H:%M",
                )
                for x in values
            ]

            if not dates or len(dates) > 10:
                raise ValueError

            now = local_now(user_id)

            if any(x <= now for x in dates):
                await message.reply_text(
                    "❌ Все даты должны быть в будущем."
                )
                return

            context.user_data["task_dates"] = dates
            context.user_data["state"] = "task_repeat"

            await message.reply_text(
                "🔁 Выбери повторение:",
                reply_markup=repeat_keyboard(),
            )

        except ValueError:
            await message.reply_text(
                "❌ Проверь формат даты.\n"
                "Пример: 10.12.2026 18:30"
            )

        return

    if state == "task_custom":
        try:
            parts = text.lower().split()

            if len(parts) != 2:
                raise ValueError

            number = float(parts[0])
            unit = parts[1]

            multipliers = {
                "минут": 1,
                "минута": 1,
                "минуты": 1,
                "час": 60,
                "часа": 60,
                "часов": 60,
                "день": 1440,
                "дня": 1440,
                "дней": 1440,
                "неделя": 10080,
                "недели": 10080,
                "недель": 10080,
                "месяц": 43200,
                "месяца": 43200,
                "месяцев": 43200,
            }

            if unit not in multipliers:
                raise ValueError

            minutes = int(number * multipliers[unit])

            if not 60 <= minutes <= 262800:
                raise ValueError

            context.user_data["repeat_type"] = "custom"
            context.user_data["repeat_minutes"] = minutes
            context.user_data["state"] = "task_priority"

            await message.reply_text(
                "⭐ Выбери приоритет:",
                reply_markup=priority_keyboard(),
            )

        except (ValueError, OverflowError):
            await message.reply_text(
                "❌ Неверный интервал.\n\n"
                "Примеры:\n"
                "1 час\n"
                "12 часов\n"
                "3 дня\n"
                "2 недели\n"
                "6 месяцев"
            )

        return

    # СОЗДАНИЕ ПЛАНА ДНЯ
    if state == "plan_date":
        try:
            dt = datetime.strptime(text, "%d.%m.%Y")

            if dt.date() < local_now(user_id).date():
                raise ValueError

            context.user_data["plan_date"] = dt.date().isoformat()
            context.user_data["state"] = "plan_text"

            await message.reply_text(
                "📝 Теперь напиши весь план на этот день.\n\n"
                "Каждое дело можно записать с новой строки.\n\n"
                "Например:\n"
                "09:00 — Завтрак\n"
                "10:00 — Учёба\n"
                "15:00 — Прогулка\n"
                "18:00 — Отдых"
            )

        except ValueError:
            await message.reply_text(
                "❌ Введи дату в формате ДД.ММ.ГГГГ."
            )

        return

    if state == "plan_text":
        if not text or len(text) > 3500:
            await message.reply_text(
                "План должен содержать от 1 до 3500 символов."
            )
            return

        context.user_data["plan_text"] = text
        context.user_data["state"] = "plan_time"

        await message.reply_text(
            "⏰ Во сколько отправить тебе весь план?\n\n"
            "Формат: ЧЧ:ММ\n"
            "Например: 08:00"
        )
        return

    if state == "plan_time":
        try:
            plan_time = datetime.strptime(text, "%H:%M").time()

            plan_date = datetime.fromisoformat(
                context.user_data["plan_date"]
            ).date()

            dt = datetime.combine(plan_date, plan_time)

            if dt <= local_now(user_id):
                await message.reply_text(
                    "❌ Время отправки должно быть в будущем."
                )
                return

            plan_id = save_plan(
                user_id,
                chat_id,
                plan_date.isoformat(),
                context.user_data["plan_text"],
                dt,
            )

            schedule_plan(context.application, plan_id)

            plan_text = context.user_data["plan_text"]

            context.user_data.clear()

            await message.reply_text(
                "✅ ПЛАН ДНЯ СОХРАНЁН!\n\n"
                f"📅 {plan_date.strftime('%d.%m.%Y')}\n"
                f"🕒 Отправка: {plan_time.strftime('%H:%M')}\n\n"
                f"{plan_text}",
                reply_markup=MAIN_MENU,
            )

        except ValueError:
            await message.reply_text(
                "❌ Введи время в формате ЧЧ:ММ."
            )

        return

    # ДОБАВЛЕНИЕ ДНЯ РОЖДЕНИЯ
    if state == "birthday_name":
        if not text or len(text) > 100:
            await message.reply_text("Слишком длинное имя.")
            return

        context.user_data["birthday_name"] = text
        context.user_data["state"] = "birthday_date"

        await message.reply_text(
            "📅 Введи дату рождения.\n\n"
            "Формат: ДД.ММ.ГГГГ\n\n"
            "Если год рождения неизвестен, укажи 01.01.2000.\n"
            "В этом случае возраст отображаться не будет."
        )
        return

    if state == "birthday_date":
        try:
            dt = datetime.strptime(text, "%d.%m.%Y")

            if dt.date() > local_now(user_id).date():
                raise ValueError

            year = dt.year

            if year == 2000 and dt.month == 1 and dt.day == 1:
                year = 0

            birthday_id = add_birthday(
                user_id,
                chat_id,
                context.user_data["birthday_name"],
                dt.month,
                dt.day,
                year,
            )

            name = context.user_data["birthday_name"]

            context.user_data.clear()

            await message.reply_text(
                "🎂 День рождения добавлен!\n\n"
                f"🎈 {name}\n"
                f"📅 {dt.strftime('%d.%m')}\n\n"
                "Я буду поздравлять тебя каждый год.",
                reply_markup=MAIN_MENU,
            )

        except ValueError:
            await message.reply_text(
                "❌ Проверь дату. Формат: ДД.ММ.ГГГГ."
            )

        return

    await message.reply_text(
        "Выбери нужный раздел в меню.",
        reply_markup=MAIN_MENU,
    )


# =========================================================
# 17. СПИСОК ДНЕЙ РОЖДЕНИЯ
# =========================================================

async def show_birthdays(message, user_id):
    birthdays = get_birthdays(user_id)

    keyboard = [
        [InlineKeyboardButton(
            "➕ Добавить день рождения",
            callback_data="birthday_add",
        )]
    ]

    for birthday in birthdays:
        keyboard.append([
            InlineKeyboardButton(
                f"🎂 {birthday['name']} — "
                f"{birthday['day']:02d}.{birthday['month']:02d}",
                callback_data=f"birthday_view:{birthday['id']}",
            )
        ])

    keyboard.append([
        InlineKeyboardButton(
            "⬅️ Назад",
            callback_data="home",
        )
    ])

    text = "🎂 ДНИ РОЖДЕНИЯ"

    if not birthdays:
        text += "\n\nПока нет сохранённых дней рождения."

    await message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


# =========================================================
# 18. ОБРАБОТКА INLINE-КНОПОК
# =========================================================

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    await query.answer()

    user_id = query.from_user.id
    chat_id = query.message.chat_id
    data = query.data

    # ГЛАВНОЕ МЕНЮ
    if data == "home":
        context.user_data.clear()

        await query.edit_message_text(
            "🏠 Главное меню"
        )

        await context.bot.send_message(
            chat_id=chat_id,
            text="Выбери нужный раздел:",
            reply_markup=MAIN_MENU,
        )
        return

    # ПОВТОРЕНИЕ
    if data.startswith("repeat:"):
        state = context.user_data

        repeat_type = data.split(":", 1)[1]

        if state.get("state") != "task_repeat":
            await query.edit_message_text(
                "Начни создание задачи заново."
            )
            return

        if repeat_type not in (
            "none",
            "daily",
            "weekly",
            "monthly",
            "custom",
        ):
            return

        if repeat_type == "custom":
            state["state"] = "task_custom"

            await query.edit_message_text(
                "⚙️ Введи собственный интервал повторения.\n\n"
                "От 1 часа до 6 месяцев.\n\n"
                "Примеры:\n"
                "1 час\n"
                "12 часов\n"
                "3 дня\n"
                "2 недели\n"
                "6 месяцев"
            )
            return

        state["repeat_type"] = repeat_type
        state["repeat_minutes"] = 0
        state["state"] = "task_priority"

        await query.edit_message_text(
            "⭐ Выбери приоритет:",
            reply_markup=priority_keyboard(),
        )
        return

    # ПРИОРИТЕТ
    if data.startswith("priority:"):
        state = context.user_data

        if state.get("state") != "task_priority":
            return

        priority = data.split(":", 1)[1]

        if priority not in ("low", "medium", "high"):
            return

        state["priority"] = priority
        state["state"] = "task_advance"

        await query.edit_message_text(
            "⏰ Нужно ли предупредить заранее?",
            reply_markup=advance_keyboard(),
        )
        return

    # ПРЕДУПРЕЖДЕНИЕ
    if data.startswith("advance:"):
        state = context.user_data

        if state.get("state") != "task_advance":
            return

        try:
            advance = int(data.split(":", 1)[1])
        except ValueError:
            return

        if advance not in (0, 5, 10, 30):
            return

        dates = state["task_dates"]

        created = []

        for dt in dates:
            task_id = add_task(
                user_id=user_id,
                chat_id=chat_id,
                text=state["task_text"],
                remind_at=dt,
                repeat_type=state["repeat_type"],
                priority=state["priority"],
                advance=advance,
                repeat_minutes=state.get("repeat_minutes", 0),
            )

            schedule_task(
                context.application,
                task_id,
            )

            created.append(dt)

        task_text = state["task_text"]
        repeat_type = state["repeat_type"]

        state.clear()

        await query.edit_message_text(
            "✅ ЗАДАЧА СОЗДАНА!\n\n"
            f"📝 {task_text}\n"
            f"📌 Количество времён: {len(created)}\n"
            f"🔁 Повторение: {repeat_type}\n"
            f"⏰ Предупреждение: {advance} мин."
        )

        await context.bot.send_message(
            chat_id=chat_id,
            text="Задача сохранена. Главное меню:",
            reply_markup=MAIN_MENU,
        )
        return

    # ДОБАВИТЬ ДЕНЬ РОЖДЕНИЯ
    if data == "birthday_add":
        context.user_data.clear()
        context.user_data["state"] = "birthday_name"

        await query.edit_message_text(
            "🎂 Напиши имя человека, чей день рождения нужно сохранить."
        )
        return

    # ПРОСМОТР ДНЯ РОЖДЕНИЯ
    if data.startswith("birthday_view:"):
        try:
            birthday_id = int(data.split(":")[1])
        except ValueError:
            return

        birthday = next(
            (
                b for b in get_birthdays(user_id)
                if b["id"] == birthday_id
            ),
            None,
        )

        if not birthday:
            await query.edit_message_text(
                "День рождения не найден.",
                reply_markup=inline_back(),
            )
            return

        await query.edit_message_text(
            "🎂 ДЕНЬ РОЖДЕНИЯ\n\n"
            f"Имя: {birthday['name']}\n"
            f"Дата: {birthday['day']:02d}.{birthday['month']:02d}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "🗑 Удалить",
                    callback_data=f"birthday_delete:{birthday_id}",
                )],
                [InlineKeyboardButton(
                    "⬅️ К списку",
                    callback_data="birthday_list",
                )],
            ]),
        )
        return

    if data == "birthday_list":
        await query.delete_message()

        await show_birthdays(
            await context.bot.get_chat(chat_id),
            user_id,
        )
        return

    # УДАЛЕНИЕ ДНЯ РОЖДЕНИЯ
    if data.startswith("birthday_delete:"):
        try:
            birthday_id = int(data.split(":")[1])
        except ValueError:
            return

        deleted = delete_birthday(birthday_id, user_id)

        await query.edit_message_text(
            "✅ День рождения удалён."
            if deleted
            else "День рождения уже отсутствует.",
            reply_markup=inline_back(),
        )
        return

    # ВЫПОЛНЕНИЕ ЗАДАЧИ
    if data.startswith("done:"):
        try:
            task_id = int(data.split(":")[1])
        except ValueError:
            return

        task = finish_task(task_id, user_id)

        if not task:
            await query.edit_message_text(
                "Задача уже выполнена или удалена."
            )
            return

        remove_jobs(context.application, "task_main", task_id)
        remove_jobs(context.application, "task_early", task_id)

        next_message = ""

        next_date = next_repeat(task)

        if next_date:
            next_id = add_task(
                user_id=user_id,
                chat_id=task["chat_id"],
                text=task["text"],
                remind_at=next_date,
                repeat_type=task["repeat_type"],
                priority=task["priority"],
                advance=task["remind_before_minutes"],
                repeat_minutes=task["repeat_minutes"],
            )

            schedule_task(context.application, next_id)

            next_message = (
                "\n\n🔁 Следующее повторение:\n"
                f"{next_date.strftime('%d.%m.%Y %H:%M')}"
            )

        await query.edit_message_text(
            "✅ Задача выполнена!" + next_message
        )
        return

    # УДАЛЕНИЕ ЗАДАЧИ
    if data.startswith("delete:"):
        try:
            task_id = int(data.split(":")[1])
        except ValueError:
            return

        deleted = delete_task(task_id, user_id)

        if deleted:
            remove_jobs(context.application, "task_main", task_id)
            remove_jobs(context.application, "task_early", task_id)

        await query.edit_message_text(
            "🗑 Задача удалена."
            if deleted
            else "Задача уже удалена."
        )
        return


# =========================================================
# 19. КОМАНДЫ И ЗАПУСК
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    context.user_data.clear()

    # Регистрируем пользователя, если его ещё нет.
    conn = db()

    conn.execute("""
        INSERT OR IGNORE INTO users (
            user_id,
            chat_id,
            utc_offset
        )
        VALUES (?, ?, 5)
    """, (user_id, chat_id))

    conn.execute("""
        UPDATE users
        SET chat_id = ?
        WHERE user_id = ?
    """, (chat_id, user_id))

    conn.commit()
    conn.close()

    offset = get_offset(user_id)

    sign = "+" if offset >= 0 else ""

    await update.message.reply_text(
        "👋 ДОБРО ПОЖАЛОВАТЬ!\n\n"
        "Я твой личный планировщик.\n\n"
        "📌 Создавай задачи\n"
        "🔁 Настраивай повторения\n"
        "🎂 Запоминай дни рождения\n"
        "📅 Планируй целый день\n"
        "🌍 Используй свой часовой пояс\n"
        "📊 Следи за статистикой\n\n"
        f"Твой часовой пояс: UTC{sign}{offset:g}\n\n"
        "Выбирай раздел в меню 👇",
        reply_markup=MAIN_MENU,
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()

    await update.message.reply_text(
        "Главное меню:",
        reply_markup=MAIN_MENU,
    )


async def post_init(application):
    init_db()

    await restore_jobs(application)

    # Проверяем дни рождения каждую минуту.
    application.job_queue.run_repeating(
        check_birthdays,
        interval=60,
        first=5,
        name="birthday_checker",
    )

    logger.info("Бот успешно запущен")


def main():
    if not TOKEN:
        raise RuntimeError(
            "Не найден токен. Добавь BOT_TOKEN в переменные окружения."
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

    logger.info("Запуск бота...")

    application.run_polling()


if __name__ == "__main__":
    main()
