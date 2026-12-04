import os
import sqlite3
import logging
import calendar

from datetime import datetime, timedelta, time
from zoneinfo import ZoneInfo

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
# НАСТРОЙКИ
# =========================================================

load_dotenv()

TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
    or os.getenv("TOKEN")
)

DB_PATH = os.getenv("DB_PATH", "reminders.db")
TIMEZONE_NAME = os.getenv("TIMEZONE", "Asia/Yekaterinburg")
TZ = ZoneInfo(TIMEZONE_NAME)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Временные данные создания задачи
user_states = {}


# =========================================================
# БАЗА ДАННЫХ
# =========================================================

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()

    # Создаём таблицу, если её ещё нет.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            remind_at TEXT NOT NULL,
            sent INTEGER DEFAULT 0
        )
    """)

    # Добавляем новые столбцы, не удаляя старые данные.
    existing_columns = {
        row["name"]
        for row in cur.execute("PRAGMA table_info(reminders)").fetchall()
    }

    new_columns = {
        "completed": "INTEGER DEFAULT 0",
        "repeat_type": "TEXT DEFAULT 'none'",
        "priority": "TEXT DEFAULT 'medium'",
        "remind_before_minutes": "INTEGER DEFAULT 0",
    }

    for column, definition in new_columns.items():
        if column not in existing_columns:
            cur.execute(
                f"ALTER TABLE reminders ADD COLUMN {column} {definition}"
            )

    conn.commit()
    conn.close()


def get_reminder(reminder_id):
    conn = get_db()
    cur = conn.cursor()

    cur.execute(
        "SELECT * FROM reminders WHERE id = ?",
        (reminder_id,)
    )

    result = cur.fetchone()
    conn.close()
    return result


def get_user_reminders(user_id):
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        SELECT * FROM reminders
        WHERE user_id = ? AND completed = 0
        ORDER BY remind_at ASC
    """, (user_id,))

    result = cur.fetchall()
    conn.close()
    return result


def add_reminder(
    user_id,
    chat_id,
    text,
    remind_at,
    repeat_type,
    priority,
    remind_before_minutes,
):
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        INSERT INTO reminders (
            user_id,
            chat_id,
            text,
            remind_at,
            sent,
            completed,
            repeat_type,
            priority,
            remind_before_minutes
        )
        VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?)
    """, (
        user_id,
        chat_id,
        text,
        remind_at.isoformat(),
        repeat_type,
        priority,
        remind_before_minutes,
    ))

    reminder_id = cur.lastrowid

    conn.commit()
    conn.close()

    return reminder_id


def delete_reminder(reminder_id, user_id):
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        DELETE FROM reminders
        WHERE id = ? AND user_id = ?
    """, (reminder_id, user_id))

    deleted = cur.rowcount > 0

    conn.commit()
    conn.close()

    return deleted


def complete_reminder(reminder_id, user_id):
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        SELECT * FROM reminders
        WHERE id = ? AND user_id = ? AND completed = 0
    """, (reminder_id, user_id))

    reminder = cur.fetchone()

    if reminder is None:
        conn.close()
        return None

    cur.execute("""
        UPDATE reminders
        SET completed = 1
        WHERE id = ?
    """, (reminder_id,))

    conn.commit()
    conn.close()

    return reminder


def get_statistics(user_id):
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        SELECT COUNT(*) AS total
        FROM reminders
        WHERE user_id = ? AND completed = 1
    """, (user_id,))
    completed = cur.fetchone()["total"]

    cur.execute("""
        SELECT COUNT(*) AS total
        FROM reminders
        WHERE user_id = ? AND completed = 0
    """, (user_id,))
    active = cur.fetchone()["total"]

    cur.execute("""
        SELECT COUNT(*) AS total
        FROM reminders
        WHERE user_id = ?
          AND completed = 0
          AND remind_at < ?
    """, (user_id, datetime.now(TZ).isoformat()))
    overdue = cur.fetchone()["total"]

    conn.close()

    return completed, active, overdue


# =========================================================
# ДАТЫ И ПОВТОРЕНИЯ
# =========================================================

def parse_datetime(value):
    dt = datetime.fromisoformat(value)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)

    return dt.astimezone(TZ)


def add_month(dt):
    year = dt.year
    month = dt.month + 1

    if month > 12:
        month = 1
        year += 1

    last_day = calendar.monthrange(year, month)[1]
    day = min(dt.day, last_day)

    return dt.replace(year=year, month=month, day=day)


def calculate_next_date(old_date, repeat_type):
    if repeat_type == "daily":
        next_date = old_date + timedelta(days=1)

    elif repeat_type == "weekly":
        next_date = old_date + timedelta(weeks=1)

    elif repeat_type == "monthly":
        next_date = add_month(old_date)

    else:
        return None

    # Пропускаем уже прошедшие даты.
    now = datetime.now(TZ)

    attempts = 0
    while next_date <= now and attempts < 2400:
        if repeat_type == "daily":
            next_date += timedelta(days=1)
        elif repeat_type == "weekly":
            next_date += timedelta(weeks=1)
        elif repeat_type == "monthly":
            next_date = add_month(next_date)

        attempts += 1

    return next_date


# =========================================================
# КЛАВИАТУРЫ
# =========================================================

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["➕ Добавить задачу", "📋 Мои задачи"],
        ["📊 Статистика", "☀️ Дайджест"],
        ["❌ Отмена"],
    ],
    resize_keyboard=True,
)

def repeat_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Без повтора", callback_data="repeat:none"),
        ],
        [
            InlineKeyboardButton("Каждый день", callback_data="repeat:daily"),
        ],
        [
            InlineKeyboardButton("Каждую неделю", callback_data="repeat:weekly"),
        ],
        [
            InlineKeyboardButton("Каждый месяц", callback_data="repeat:monthly"),
        ],
    ])


def priority_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🟢 Низкий", callback_data="priority:low"),
        ],
        [
            InlineKeyboardButton("🟡 Средний", callback_data="priority:medium"),
        ],
        [
            InlineKeyboardButton("🔴 Высокий", callback_data="priority:high"),
        ],
    ])


def advance_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Без предупреждения", callback_data="advance:0"),
        ],
        [
            InlineKeyboardButton("За 5 минут", callback_data="advance:5"),
            InlineKeyboardButton("За 10 минут", callback_data="advance:10"),
        ],
        [
            InlineKeyboardButton("За 30 минут", callback_data="advance:30"),
        ],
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
            ),
        ]
    ])


# =========================================================
# ПЛАНИРОВЩИК НАПОМИНАНИЙ
# =========================================================

def remove_jobs(job_queue, reminder_id):
    for suffix in ("main", "early"):
        name = f"reminder_{suffix}_{reminder_id}"

        for job in job_queue.get_jobs_by_name(name):
            job.schedule_removal()


def schedule_reminder(application, reminder_id):
    reminder = get_reminder(reminder_id)

    if reminder is None:
        return

    if reminder["completed"] or reminder["sent"]:
        return

    job_queue = application.job_queue

    if job_queue is None:
        logger.error("JobQueue недоступен. Проверь requirements.txt.")
        return

    remove_jobs(job_queue, reminder_id)

    remind_at = parse_datetime(reminder["remind_at"])
    now = datetime.now(TZ)

    # Основное напоминание.
    main_delay = max(remind_at - now, timedelta(seconds=0))

    job_queue.run_once(
        send_reminder,
        when=main_delay,
        data=reminder_id,
        name=f"reminder_main_{reminder_id}",
    )

    # Предупреждение заранее.
    advance = reminder["remind_before_minutes"]

    if advance > 0:
        early_at = remind_at - timedelta(minutes=advance)

        if early_at > now:
            job_queue.run_once(
                send_early_reminder,
                when=early_at - now,
                data=reminder_id,
                name=f"reminder_early_{reminder_id}",
            )


async def send_early_reminder(context: ContextTypes.DEFAULT_TYPE):
    reminder_id = context.job.data
    reminder = get_reminder(reminder_id)

    if reminder is None or reminder["completed"] or reminder["sent"]:
        return

    try:
        await context.bot.send_message(
            chat_id=reminder["chat_id"],
            text=(
                "⏰ **Скоро напоминание!**\n\n"
                f"Через {reminder['remind_before_minutes']} мин:\n"
                f"📝 {reminder['text']}"
            ),
            parse_mode="Markdown",
        )
    except Exception:
        logger.exception("Не удалось отправить предварительное напоминание")


async def send_reminder(context: ContextTypes.DEFAULT_TYPE):
    reminder_id = context.job.data
    reminder = get_reminder(reminder_id)

    if reminder is None or reminder["completed"] or reminder["sent"]:
        return

    priority_names = {
        "low": "🟢 Низкий",
        "medium": "🟡 Средний",
        "high": "🔴 Высокий",
    }

    priority = priority_names.get(reminder["priority"], "🟡 Средний")

    try:
        await context.bot.send_message(
            chat_id=reminder["chat_id"],
            text=(
                "🔔 **НАПОМИНАНИЕ**\n\n"
                f"📝 {reminder['text']}\n"
                f"⭐ Приоритет: {priority}"
            ),
            parse_mode="Markdown",
            reply_markup=reminder_keyboard(reminder_id),
        )

        conn = get_db()
        conn.execute(
            "UPDATE reminders SET sent = 1 WHERE id = ?",
            (reminder_id,)
        )
        conn.commit()
        conn.close()

    except Exception:
        logger.exception("Не удалось отправить напоминание")


async def restore_reminders(application):
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        SELECT id FROM reminders
        WHERE completed = 0 AND sent = 0
    """)

    reminders = cur.fetchall()
    conn.close()

    for reminder in reminders:
        schedule_reminder(application, reminder["id"])

    logger.info("Восстановлено напоминаний: %s", len(reminders))


# =========================================================
# СПИСОК ЗАДАЧ И ДАЙДЖЕСТ
# =========================================================

def format_reminder(reminder):
    dt = parse_datetime(reminder["remind_at"])

    repeat_names = {
        "none": "Без повтора",
        "daily": "Каждый день",
        "weekly": "Каждую неделю",
        "monthly": "Каждый месяц",
    }

    priority_names = {
        "low": "🟢 Низкий",
        "medium": "🟡 Средний",
        "high": "🔴 Высокий",
    }

    status = "🔔 Уведомление отправлено" if reminder["sent"] else "⏳ Ожидает"

    return (
        f"📝 **{reminder['text']}**\n"
        f"📅 {dt.strftime('%d.%m.%Y в %H:%M')}\n"
        f"⭐ Приоритет: {priority_names.get(reminder['priority'], 'Средний')}\n"
        f"🔁 Повтор: {repeat_names.get(reminder['repeat_type'], 'Нет')}\n"
        f"{status}"
    )


async def show_tasks(message, user_id):
    reminders = get_user_reminders(user_id)

    if not reminders:
        await message.reply_text(
            "📋 У тебя пока нет активных задач.",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    await message.reply_text(
        f"📋 Твои активные задачи: {len(reminders)}",
        reply_markup=MAIN_KEYBOARD,
    )

    for reminder in reminders[:30]:
        await message.reply_text(
            format_reminder(reminder),
            parse_mode="Markdown",
            reply_markup=reminder_keyboard(reminder["id"]),
        )


def get_today_reminders(user_id):
    today = datetime.now(TZ).date()
    reminders = get_user_reminders(user_id)

    result = []

    for reminder in reminders:
        dt = parse_datetime(reminder["remind_at"])

        if dt.date() == today:
            result.append(reminder)

    return result


async def show_digest(message, user_id):
    reminders = get_today_reminders(user_id)

    if not reminders:
        await message.reply_text(
            "☀️ На сегодня задач нет. Отличный повод заняться чем-нибудь полезным!",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    lines = ["☀️ **ТВОЙ ДАЙДЖЕСТ НА СЕГОДНЯ**\n"]

    for index, reminder in enumerate(reminders, start=1):
        dt = parse_datetime(reminder["remind_at"])

        lines.append(
            f"{index}. **{reminder['text']}**\n"
            f"   🕒 {dt.strftime('%H:%M')}"
        )

    await message.reply_text(
        "\n\n".join(lines),
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


async def daily_digest(context: ContextTypes.DEFAULT_TYPE):
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        SELECT DISTINCT chat_id
        FROM reminders
        WHERE completed = 0
    """)

    chats = cur.fetchall()
    conn.close()

    today = datetime.now(TZ).date()

    for chat in chats:
        chat_id = chat["chat_id"]

        conn = get_db()
        cur = conn.cursor()

        cur.execute("""
            SELECT * FROM reminders
            WHERE chat_id = ? AND completed = 0
            ORDER BY remind_at ASC
        """, (chat_id,))

        reminders = cur.fetchall()
        conn.close()

        today_reminders = []

        for reminder in reminders:
            if parse_datetime(reminder["remind_at"]).date() == today:
                today_reminders.append(reminder)

        if not today_reminders:
            continue

        lines = ["☀️ **ДОБРОЕ УТРО! ТВОИ ЗАДАЧИ НА СЕГОДНЯ**\n"]

        for index, reminder in enumerate(today_reminders, start=1):
            dt = parse_datetime(reminder["remind_at"])
            lines.append(
                f"{index}. {dt.strftime('%H:%M')} — {reminder['text']}"
            )

        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="\n".join(lines),
                parse_mode="Markdown",
            )
        except Exception:
            logger.exception("Не удалось отправить утренний дайджест")


# =========================================================
# СОЗДАНИЕ ЗАДАЧ
# =========================================================

async def start_creation(message, user_id):
    user_states[user_id] = {"step": "text"}

    await message.reply_text(
        "📝 Напиши, что нужно сделать.\n\n"
        "Например: Подготовиться к контрольной",
        reply_markup=MAIN_KEYBOARD,
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    user_id = update.effective_user.id
    text = message.text.strip()

    if text == "➕ Добавить задачу":
        await start_creation(message, user_id)
        return

    if text == "📋 Мои задачи":
        await show_tasks(message, user_id)
        return

    if text == "📊 Статистика":
        completed, active, overdue = get_statistics(user_id)

        await message.reply_text(
            "📊 **ТВОЯ СТАТИСТИКА**\n\n"
            f"✅ Выполнено задач: {completed}\n"
            f"📌 Активных задач: {active}\n"
            f"⚠️ Просроченных задач: {overdue}",
            parse_mode="Markdown",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    if text == "☀️ Дайджест":
        await show_digest(message, user_id)
        return

    if text == "❌ Отмена":
        user_states.pop(user_id, None)

        await message.reply_text(
            "Действие отменено.",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    state = user_states.get(user_id)

    if not state:
        await message.reply_text(
            "Выбери действие в меню 👇",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    if state["step"] == "text":
        if len(text) > 500:
            await message.reply_text("Слишком длинное название. Максимум 500 символов.")
            return

        state["text"] = text
        state["step"] = "datetime"

        await message.reply_text(
            "📅 Теперь напиши дату и время напоминания.\n\n"
            "Формат: **ДД.ММ.ГГГГ ЧЧ:ММ**\n"
            "Например: `10.12.2026 18:30`",
            parse_mode="Markdown",
        )
        return

    if state["step"] == "datetime":
        try:
            dt = datetime.strptime(text, "%d.%m.%Y %H:%M")
            dt = dt.replace(tzinfo=TZ)

            if dt <= datetime.now(TZ):
                await message.reply_text(
                    "Это время уже прошло. Укажи будущую дату и время."
                )
                return

        except ValueError:
            await message.reply_text(
                "Не понял дату. Напиши в формате ДД.ММ.ГГГГ ЧЧ:ММ."
            )
            return

        state["remind_at"] = dt
        state["step"] = "repeat"

        await message.reply_text(
            "🔁 Как часто повторять задачу?",
            reply_markup=repeat_keyboard(),
        )
        return


# =========================================================
# ОБРАБОТКА КНОПОК
# =========================================================

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    data = query.data

    # Выбор повторения.
    if data.startswith("repeat:"):
        state = user_states.get(user_id)

        if not state or state.get("step") != "repeat":
            await query.message.reply_text("Начни создание задачи заново.")
            return

        repeat_type = data.split(":", 1)[1]

        if repeat_type not in ("none", "daily", "weekly", "monthly"):
            return

        state["repeat_type"] = repeat_type
        state["step"] = "priority"

        await query.edit_message_text(
            "⭐ Выбери приоритет задачи:",
            reply_markup=priority_keyboard(),
        )
        return

    # Выбор приоритета.
    if data.startswith("priority:"):
        state = user_states.get(user_id)

        if not state or state.get("step") != "priority":
            await query.message.reply_text("Начни создание задачи заново.")
            return

        priority = data.split(":", 1)[1]

        if priority not in ("low", "medium", "high"):
            return

        state["priority"] = priority
        state["step"] = "advance"

        await query.edit_message_text(
            "⏰ Нужно ли предупредить тебя заранее?",
            reply_markup=advance_keyboard(),
        )
        return

    # Выбор предварительного уведомления.
    if data.startswith("advance:"):
        state = user_states.get(user_id)

        if not state or state.get("step") != "advance":
            await query.message.reply_text("Начни создание задачи заново.")
            return

        try:
            advance = int(data.split(":", 1)[1])
        except ValueError:
            return

        if advance not in (0, 5, 10, 30):
            return

        state["advance"] = advance

        reminder_id = add_reminder(
            user_id=user_id,
            chat_id=query.message.chat_id,
            text=state["text"],
            remind_at=state["remind_at"],
            repeat_type=state["repeat_type"],
            priority=state["priority"],
            remind_before_minutes=advance,
        )

        schedule_reminder(context.application, reminder_id)

        user_states.pop(user_id, None)

        await query.edit_message_text(
            "✅ **Задача успешно создана!**\n\n"
            f"📝 {state['text']}\n"
            f"📅 {state['remind_at'].strftime('%d.%m.%Y в %H:%M')}\n"
            f"🔁 Повтор: {state['repeat_type']}\n"
            f"⏰ Предупреждение заранее: {advance} мин.",
            parse_mode="Markdown",
        )
        return

    # Выполнение задачи.
    if data.startswith("done:"):
        try:
            reminder_id = int(data.split(":", 1)[1])
        except ValueError:
            return

        reminder = complete_reminder(reminder_id, user_id)

        if reminder is None:
            await query.edit_message_text("Эта задача уже выполнена или удалена.")
            return

        remove_jobs(context.application.job_queue, reminder_id)

        next_message = ""

        repeat_type = reminder["repeat_type"]

        if repeat_type in ("daily", "weekly", "monthly"):
            old_date = parse_datetime(reminder["remind_at"])
            next_date = calculate_next_date(old_date, repeat_type)

            if next_date is not None:
                next_id = add_reminder(
                    user_id=reminder["user_id"],
                    chat_id=reminder["chat_id"],
                    text=reminder["text"],
                    remind_at=next_date,
                    repeat_type=repeat_type,
                    priority=reminder["priority"],
                    remind_before_minutes=reminder["remind_before_minutes"],
                )

                schedule_reminder(context.application, next_id)

                next_message = (
                    "\n\n🔁 Следующее повторение создано:\n"
                    f"{next_date.strftime('%d.%m.%Y в %H:%M')}"
                )

        await query.edit_message_text(
            "✅ Задача отмечена как выполненная!" + next_message
        )
        return

    # Удаление задачи.
    if data.startswith("delete:"):
        try:
            reminder_id = int(data.split(":", 1)[1])
        except ValueError:
            return

        deleted = delete_reminder(reminder_id, user_id)

        if deleted:
            remove_jobs(context.application.job_queue, reminder_id)
            await query.edit_message_text("🗑 Задача удалена.")
        else:
            await query.edit_message_text("Задача уже удалена.")

        return


# =========================================================
# КОМАНДЫ
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_states.pop(update.effective_user.id, None)

    await update.message.reply_text(
        "👋 **Привет! Я твой бот-планировщик.**\n\n"
        "Я помогу тебе не забывать о важных делах.\n\n"
        "Что я умею:\n"
        "➕ Создавать задачи\n"
        "🔁 Повторять задачи\n"
        "⏰ Напоминать заранее\n"
        "☀️ Отправлять утренний дайджест\n"
        "📊 Вести статистику\n\n"
        "Выбирай действие в меню 👇",
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_states.pop(update.effective_user.id, None)

    await update.message.reply_text(
        "Создание задачи отменено.",
        reply_markup=MAIN_KEYBOARD,
    )


async def post_init(application):
    init_db()

    await restore_reminders(application)

    # Ежедневный дайджест в 08:00 по выбранному часовому поясу.
    application.job_queue.run_daily(
        daily_digest,
        time=time(hour=8, minute=0, tzinfo=TZ),
        name="daily_digest",
    )

    logger.info("Бот запущен. Часовой пояс: %s", TIMEZONE_NAME)


# =========================================================
# ЗАПУСК
# =========================================================

def main():
    if not TOKEN:
        raise RuntimeError(
            "Не найден токен бота. Добавь BOT_TOKEN в переменные окружения FadeHost."
        )

    application = (
        Application.builder()
        .token(TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("cancel", cancel))

    application.add_handler(
        CallbackQueryHandler(handle_callback)
    )

    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)
    )

    logger.info("Запускаю Telegram-бота...")
    application.run_polling()


if __name__ == "__main__":
    main()
