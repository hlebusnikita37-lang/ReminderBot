
import os
import sqlite3
import logging
import calendar

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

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

# ---------------- НАСТРОЙКИ ----------------

TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
DB_PATH = os.getenv("DB_PATH", "bot.db")
TIMEZONE = ZoneInfo(os.getenv("TZ", "Europe/Moscow"))

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

MENU = ReplyKeyboardMarkup(
    [
        ["➕ Добавить задачу", "📋 Мои задачи"],
        ["📊 Статистика", "ℹ️ Помощь"],
    ],
    resize_keyboard=True,
)

PRIORITIES = {
    "Низкий": "🟢 Низкий",
    "Средний": "🟡 Средний",
    "Высокий": "🔴 Высокий",
}

# ---------------- БАЗА ДАННЫХ ----------------

def db():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                due_at TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT 'Средний',
                repeat_type TEXT NOT NULL DEFAULT 'Нет',
                advance_minutes INTEGER NOT NULL DEFAULT 0,
                notified_for TEXT,
                early_sent_for TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                completed_at TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                digest_sent_date TEXT
            )
        """)


def register_user(user_id):
    with db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id) VALUES (?)",
            (user_id,),
        )


def parse_date(value):
    return datetime.fromisoformat(value).replace(tzinfo=TIMEZONE)


def format_date(value):
    return parse_date(value).strftime("%d.%m.%Y в %H:%M")


# ---------------- ПОВТОРЕНИЯ ----------------

def add_months(value, months=1):
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])

    return value.replace(year=year, month=month, day=day)


def next_occurrence(value, repeat_type):
    if repeat_type == "Каждый день":
        return value + timedelta(days=1)

    if repeat_type == "Каждую неделю":
        return value + timedelta(weeks=1)

    if repeat_type == "Каждый месяц":
        return add_months(value)

    return None


# ---------------- СОЗДАНИЕ ЗАДАЧИ ----------------

async def start_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["step"] = "title"

    await update.message.reply_text(
        "✏️ Напиши название задачи:",
        reply_markup=ReplyKeyboardMarkup(
            [["❌ Отмена"]],
            resize_keyboard=True,
        ),
    )


async def handle_wizard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    step = context.user_data.get("step")

    if text == "❌ Отмена":
        context.user_data.pop("step", None)
        await update.message.reply_text(
            "Создание задачи отменено.",
            reply_markup=MENU,
        )
        return

    if step == "title":
        if len(text) > 200:
            await update.message.reply_text(
                "Название слишком длинное. Напиши короче (до 200 символов)."
            )
            return

        context.user_data["new_title"] = text
        context.user_data["step"] = "date"

        await update.message.reply_text(
            "📅 Напиши дату и время напоминания в формате:\n"
            "04.12.2026 18:30"
        )
        return

    if step == "date":
        try:
            due = datetime.strptime(text, "%d.%m.%Y %H:%M")
            due = due.replace(tzinfo=TIMEZONE)

            if due <= datetime.now(TIMEZONE):
                await update.message.reply_text(
                    "Это время уже прошло. Укажи будущую дату и время."
                )
                return

            context.user_data["new_due"] = due.isoformat()
            context.user_data["step"] = "priority"

            keyboard = ReplyKeyboardMarkup(
                [
                    ["🟢 Низкий", "🟡 Средний"],
                    ["🔴 Высокий"],
                    ["❌ Отмена"],
                ],
                resize_keyboard=True,
            )

            await update.message.reply_text(
                "Выбери приоритет задачи:",
                reply_markup=keyboard,
            )
        except ValueError:
            await update.message.reply_text(
                "Не получилось распознать дату.\n"
                "Пример: 04.12.2026 18:30"
            )
        return

    if step == "priority":
        priority_map = {
            "🟢 Низкий": "Низкий",
            "🟡 Средний": "Средний",
            "🔴 Высокий": "Высокий",
        }

        if text not in priority_map:
            await update.message.reply_text("Выбери приоритет кнопкой.")
            return

        context.user_data["new_priority"] = priority_map[text]
        context.user_data["step"] = "repeat"

        keyboard = ReplyKeyboardMarkup(
            [
                ["Без повторения"],
                ["Каждый день", "Каждую неделю"],
                ["Каждый месяц"],
                ["❌ Отмена"],
            ],
            resize_keyboard=True,
        )

        await update.message.reply_text(
            "🔁 Как часто повторять задачу?",
            reply_markup=keyboard,
        )
        return

    if step == "repeat":
        allowed = [
            "Без повторения",
            "Каждый день",
            "Каждую неделю",
            "Каждый месяц",
        ]

        if text not in allowed:
            await update.message.reply_text("Выбери вариант кнопкой.")
            return

        context.user_data["new_repeat"] = (
            "Нет" if text == "Без повторения" else text
        )
        context.user_data["step"] = "advance"

        keyboard = ReplyKeyboardMarkup(
            [
                ["Без дополнительного напоминания"],
                ["За 5 минут", "За 10 минут"],
                ["За 30 минут", "За 1 час"],
                ["За 1 день"],
                ["❌ Отмена"],
            ],
            resize_keyboard=True,
        )

        await update.message.reply_text(
            "⏰ Когда напомнить заранее?",
            reply_markup=keyboard,
        )
        return

    if step == "advance":
        advance_map = {
            "Без дополнительного напоминания": 0,
            "За 5 минут": 5,
            "За 10 минут": 10,
            "За 30 минут": 30,
            "За 1 час": 60,
            "За 1 день": 1440,
        }

        if text not in advance_map:
            await update.message.reply_text("Выбери вариант кнопкой.")
            return

        user_id = update.effective_user.id
        register_user(user_id)

        with db() as conn:
            conn.execute("""
                INSERT INTO tasks (
                    user_id, title, due_at, priority,
                    repeat_type, advance_minutes, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                user_id,
                context.user_data["new_title"],
                context.user_data["new_due"],
                context.user_data["new_priority"],
                context.user_data["new_repeat"],
                advance_map[text],
                datetime.now(TIMEZONE).isoformat(),
            ))

        title = context.user_data["new_title"]
        due = format_date(context.user_data["new_due"])

        context.user_data.clear()

        await update.message.reply_text(
            f"✅ Задача добавлена!\n\n"
            f"📝 {title}\n"
            f"📅 {due}\n"
            f"Приоритет: {PRIORITIES[context.user_data.get('new_priority', 'Средний')] if False else 'сохранён'}",
            reply_markup=MENU,
        )
        return


# ---------------- СПИСОК ЗАДАЧ ----------------

def make_list(user_id):
    with db() as conn:
        tasks = conn.execute("""
            SELECT * FROM tasks
            WHERE user_id = ? AND status = 'active'
            ORDER BY due_at ASC
        """, (user_id,)).fetchall()

    if not tasks:
        return (
            "📋 У тебя пока нет активных задач.",
            InlineKeyboardMarkup([]),
        )

    lines = ["📋 **Твои задачи:**\n"]
    buttons = []

    for task in tasks:
        priority = PRIORITIES.get(task["priority"], task["priority"])

        lines.append(
            f"**{task['title']}**\n"
            f"📅 {format_date(task['due_at'])}\n"
            f"Приоритет: {priority}\n"
            f"Повтор: {task['repeat_type']}\n"
        )

        buttons.append([
            InlineKeyboardButton(
                f"✅ Выполнить: {task['title'][:25]}",
                callback_data=f"done:{task['id']}",
            ),
            InlineKeyboardButton(
                "🗑 Удалить",
                callback_data=f"delete:{task['id']}",
            ),
        ])

    return "\n".join(lines), InlineKeyboardMarkup(buttons)


async def show_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    # ВАЖНО: текст и клавиатура передаются отдельно.
    message_text, keyboard = make_list(user_id)

    await update.message.reply_text(
        message_text,
        reply_markup=keyboard,
        parse_mode="Markdown",
    )


# ---------------- КНОПКИ ЗАДАЧ ----------------

async def task_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    action, task_id_text = query.data.split(":")
    task_id = int(task_id_text)
    user_id = query.from_user.id

    with db() as conn:
        task = conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND user_id = ?",
            (task_id, user_id),
        ).fetchone()

        if not task:
            await query.edit_message_text("Задача не найдена.")
            return

        if action == "done":
            conn.execute("""
                UPDATE tasks
                SET status = 'completed', completed_at = ?
                WHERE id = ? AND user_id = ?
            """, (
                datetime.now(TIMEZONE).isoformat(),
                task_id,
                user_id,
            ))

            await query.edit_message_text(
                f"✅ Задача «{task['title']}» выполнена!"
            )

        elif action == "delete":
            conn.execute(
                "DELETE FROM tasks WHERE id = ? AND user_id = ?",
                (task_id, user_id),
            )

            await query.edit_message_text(
                f"🗑 Задача «{task['title']}» удалена."
            )


# ---------------- СТАТИСТИКА ----------------

async def show_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    with db() as conn:
        completed = conn.execute("""
            SELECT COUNT(*) FROM tasks
            WHERE user_id = ? AND status = 'completed'
        """, (user_id,)).fetchone()[0]

        active = conn.execute("""
            SELECT COUNT(*) FROM tasks
            WHERE user_id = ? AND status = 'active'
        """, (user_id,)).fetchone()[0]

    await update.message.reply_text(
        "📊 **Твоя статистика**\n\n"
        f"✅ Выполнено задач: {completed}\n"
        f"📌 Активных задач: {active}\n"
        f"📚 Всего создано: {completed + active}",
        reply_markup=MENU,
        parse_mode="Markdown",
    )


# ---------------- УТРЕННИЙ ДАЙДЖЕСТ ----------------

async def send_digest(user_id, context):
    today = datetime.now(TIMEZONE).date()

    with db() as conn:
        tasks = conn.execute("""
            SELECT * FROM tasks
            WHERE user_id = ? AND status = 'active'
        """, (user_id,)).fetchall()

    today_tasks = [
        task for task in tasks
        if parse_date(task["due_at"]).date() == today
    ]

    if not today_tasks:
        message = "☀️ Доброе утро! На сегодня активных задач нет."
    else:
        message = "☀️ **Твои задачи на сегодня:**\n\n"

        for task in today_tasks:
            message += (
                f"• {task['title']}\n"
                f"  🕒 {parse_date(task['due_at']).strftime('%H:%M')}\n"
                f"  {PRIORITIES.get(task['priority'], task['priority'])}\n\n"
            )

    await context.bot.send_message(
        chat_id=user_id,
        text=message,
        parse_mode="Markdown",
    )


# ---------------- ПРОВЕРКА НАПОМИНАНИЙ ----------------

async def check_reminders(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(TIMEZONE)

    with db() as conn:
        tasks = conn.execute("""
            SELECT * FROM tasks
            WHERE status = 'active'
        """).fetchall()

        users = conn.execute("SELECT * FROM users").fetchall()

    for task in tasks:
        try:
            due = parse_date(task["due_at"])
            due_key = task["due_at"]

            # Напоминание заранее
            advance = task["advance_minutes"]

            if advance > 0 and now < due:
                early_time = due - timedelta(minutes=advance)

                if now >= early_time and task["early_sent_for"] != due_key:
                    await context.bot.send_message(
                        chat_id=task["user_id"],
                        text=(
                            f"⏰ Скоро напоминание!\n\n"
                            f"📝 {task['title']}\n"
                            f"До задачи осталось примерно {advance} минут."
                        ),
                    )

                    with db() as conn:
                        conn.execute(
                            "UPDATE tasks SET early_sent_for = ? WHERE id = ?",
                            (due_key, task["id"]),
                        )

            # Основное напоминание
            if now >= due and task["notified_for"] != due_key:
                await context.bot.send_message(
                    chat_id=task["user_id"],
                    text=(
                        f"🔔 **Напоминание!**\n\n"
                        f"📝 {task['title']}\n"
                        f"Приоритет: {PRIORITIES.get(task['priority'], task['priority'])}"
                    ),
                    parse_mode="Markdown",
                )

                next_due = next_occurrence(due, task["repeat_type"])

                with db() as conn:
                    if next_due:
                        # Если бот был выключен, пропускаем уже прошедшие даты.
                        while next_due <= now:
                            next_due = next_occurrence(
                                next_due,
                                task["repeat_type"],
                            )

                        conn.execute("""
                            UPDATE tasks
                            SET due_at = ?, notified_for = NULL,
                                early_sent_for = NULL
                            WHERE id = ?
                        """, (next_due.isoformat(), task["id"]))
                    else:
                        conn.execute("""
                            UPDATE tasks
                            SET notified_for = ?
                            WHERE id = ?
                        """, (due_key, task["id"]))

        except Exception:
            logger.exception("Ошибка при обработке напоминания")

    # Дайджест каждый день после 08:00
    for user in users:
        try:
            user_id = user["user_id"]
            today_key = now.date().isoformat()

            if (
                now.hour >= 8
                and user["digest_sent_date"] != today_key
            ):
                await send_digest(user_id, context)

                with db() as conn:
                    conn.execute(
                        "UPDATE users SET digest_sent_date = ? WHERE user_id = ?",
                        (today_key, user_id),
                    )

        except Exception:
            logger.exception("Ошибка при отправке дайджеста")


# ---------------- КОМАНДЫ И МЕНЮ ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    register_user(update.effective_user.id)
    context.user_data.clear()

    await update.message.reply_text(
        "Привет! 👋\n\n"
        "Я бот-напоминатель. Помогу следить за задачами, "
        "сроками и планами.\n\n"
        "Выбери действие в меню ниже.",
        reply_markup=MENU,
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "ℹ️ **Как пользоваться ботом**\n\n"
        "➕ Добавить задачу — создать напоминание.\n"
        "📋 Мои задачи — посмотреть, выполнить или удалить задачи.\n"
        "📊 Статистика — посмотреть прогресс.\n\n"
        "При создании задачи можно выбрать повторение "
        "и дополнительное напоминание заранее.\n\n"
        "Для отмены создания задачи нажми «❌ Отмена».",
        reply_markup=MENU,
        parse_mode="Markdown",
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "Действие отменено.",
        reply_markup=MENU,
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text

    # Если пользователь находится в процессе создания задачи
    if context.user_data.get("step"):
        await handle_wizard(update, context)
        return

    if text == "➕ Добавить задачу":
        await start_add(update, context)

    elif text == "📋 Мои задачи":
        await show_list(update, context)

    elif text == "📊 Статистика":
        await show_stats(update, context)

    elif text == "ℹ️ Помощь":
        await help_command(update, context)

    else:
        await update.message.reply_text(
            "Не понял команду. Используй кнопки меню.",
            reply_markup=MENU,
        )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.exception("Ошибка при обработке обновления:", exc_info=context.error)


# ---------------- ЗАПУСК ----------------

def main():
    if not TOKEN:
        raise RuntimeError(
            "Не найден токен. Добавь BOT_TOKEN в переменные окружения FadeHost."
        )

    init_db()

    application = Application.builder().token(TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("cancel", cancel))

    application.add_handler(
        CallbackQueryHandler(task_callback, pattern=r"^(done|delete):")
    )

    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)
    )

    application.add_error_handler(error_handler)

    # Проверка напоминаний каждые 30 секунд
    application.job_queue.run_repeating(
        check_reminders,
        interval=30,
        first=10,
    )

    logger.info("Бот запущен.")
    application.run_polling()


if __name__ == "__main__":
    main()
