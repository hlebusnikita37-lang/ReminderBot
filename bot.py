
import os
import sqlite3
import logging
import calendar

from pathlib import Path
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


# =====================================
# 1. НАСТРОЙКИ
# =====================================

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN")
TIMEZONE = os.getenv("TIMEZONE", "Asia/Yekaterinburg")
DB_PATH = Path(os.getenv("DB_PATH", "reminders.db"))

TZ = ZoneInfo(TIMEZONE)

if not TOKEN:
    raise ValueError("Не найден BOT_TOKEN")

DB_PATH.parent.mkdir(parents=True, exist_ok=True)


# =====================================
# 2. ЛОГИРОВАНИЕ
# =====================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)

logger = logging.getLogger(__name__)


# =====================================
# 3. МЕНЮ
# =====================================

MAIN_MENU = ReplyKeyboardMarkup(
    [
        ["➕ Добавить задачу"],
        ["📋 Мои задачи", "📊 Статистика"],
        ["🌅 Дайджест", "⚙️ Настройки"],
    ],
    resize_keyboard=True
)

BACK = "⬅️ Назад"

PRIORITIES = {
    "low": "🟢 Низкий",
    "medium": "🟡 Средний",
    "high": "🔴 Высокий",
}

REPEATS = {
    "none": "Без повтора",
    "daily": "Каждый день",
    "weekly": "Каждую неделю",
    "monthly": "Каждый месяц",
}


# =====================================
# 4. БАЗА ДАННЫХ
# =====================================

def connect_db():
    return sqlite3.connect(DB_PATH)


def init_db():
    with connect_db() as conn:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                remind_at TEXT NOT NULL,
                sent INTEGER DEFAULT 0,
                completed INTEGER DEFAULT 0,
                priority TEXT DEFAULT 'medium',
                repeat_type TEXT DEFAULT 'none',
                early_minutes INTEGER DEFAULT 10
            )
        """)

        # Миграция старой базы данных

        columns = [
            row[1]
            for row in conn.execute(
                "PRAGMA table_info(reminders)"
            ).fetchall()
        ]

        migrations = {
            "completed": "INTEGER DEFAULT 0",
            "priority": "TEXT DEFAULT 'medium'",
            "repeat_type": "TEXT DEFAULT 'none'",
            "early_minutes": "INTEGER DEFAULT 10",
        }

        for column, definition in migrations.items():
            if column not in columns:
                conn.execute(
                    f"ALTER TABLE reminders ADD COLUMN {column} {definition}"
                )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                digest_enabled INTEGER DEFAULT 1
            )
        """)


def register_user(user_id, chat_id):
    with connect_db() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO settings
            (user_id, chat_id, digest_enabled)
            VALUES (?, ?, 1)
        """, (user_id, chat_id))

        conn.execute("""
            UPDATE settings SET chat_id = ?
            WHERE user_id = ?
        """, (chat_id, user_id))


def add_reminder(user_id, chat_id, text, remind_at, priority, repeat):
    with connect_db() as conn:
        cursor = conn.execute("""
            INSERT INTO reminders
            (user_id, chat_id, text, remind_at, priority, repeat_type)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            user_id,
            chat_id,
            text,
            remind_at.isoformat(),
            priority,
            repeat
        ))

        return cursor.lastrowid


def get_reminders(user_id):
    with connect_db() as conn:
        return conn.execute("""
            SELECT id, text, remind_at, priority, repeat_type
            FROM reminders
            WHERE user_id = ?
            AND sent = 0
            AND completed = 0
            ORDER BY remind_at
        """, (user_id,)).fetchall()


def get_reminder(reminder_id, user_id):
    with connect_db() as conn:
        return conn.execute("""
            SELECT id, chat_id, text, remind_at,
                   priority, repeat_type, completed
            FROM reminders
            WHERE id = ? AND user_id = ?
        """, (reminder_id, user_id)).fetchone()


def delete_reminder(reminder_id, user_id):
    with connect_db() as conn:
        cursor = conn.execute("""
            DELETE FROM reminders
            WHERE id = ? AND user_id = ?
        """, (reminder_id, user_id))

        return cursor.rowcount > 0


def complete_reminder(reminder_id, user_id):
    with connect_db() as conn:
        cursor = conn.execute("""
            UPDATE reminders
            SET completed = 1
            WHERE id = ? AND user_id = ?
            AND completed = 0 AND sent = 0
        """, (reminder_id, user_id))

        return cursor.rowcount > 0


# =====================================
# 5. ПОВТОРЕНИЕ ЗАДАЧ
# =====================================

def next_occurrence(date, repeat_type):
    if repeat_type == "daily":
        return date + timedelta(days=1)

    if repeat_type == "weekly":
        return date + timedelta(weeks=1)

    if repeat_type == "monthly":
        year = date.year
        month = date.month + 1

        if month > 12:
            month = 1
            year += 1

        day = min(
            date.day,
            calendar.monthrange(year, month)[1]
        )

        return date.replace(
            year=year,
            month=month,
            day=day
        )

    return None


# =====================================
# 6. НАПОМИНАНИЯ
# =====================================

def remove_jobs(application, reminder_id):
    for name in (
        f"reminder_{reminder_id}",
        f"early_{reminder_id}"
    ):
        for job in application.job_queue.get_jobs_by_name(name):
            job.schedule_removal()


def schedule_reminder(application, reminder_id, remind_at):
    remove_jobs(application, reminder_id)

    now = datetime.now(TZ)

    seconds = max(
        0,
        (remind_at - now).total_seconds()
    )

    # Уведомление за 10 минут

    if seconds > 600:
        application.job_queue.run_once(
            send_early_reminder,
            when=seconds - 600,
            data=reminder_id,
            name=f"early_{reminder_id}"
        )

    # Основное уведомление

    application.job_queue.run_once(
        send_reminder,
        when=seconds,
        data=reminder_id,
        name=f"reminder_{reminder_id}"
    )


async def send_early_reminder(context):
    reminder_id = context.job.data

    with connect_db() as conn:
        reminder = conn.execute("""
            SELECT chat_id, text, remind_at, sent, completed
            FROM reminders WHERE id = ?
        """, (reminder_id,)).fetchone()

    if not reminder:
        return

    chat_id, text, date_string, sent, completed = reminder

    if sent or completed:
        return

    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            "⏰ Скоро напоминание!\n\n"
            f"📝 {text}\n"
            "До выполнения осталось около 10 минут."
        )
    )


async def send_reminder(context):
    reminder_id = context.job.data

    with connect_db() as conn:
        reminder = conn.execute("""
            SELECT chat_id, text, remind_at, repeat_type
            FROM reminders
            WHERE id = ? AND sent = 0 AND completed = 0
        """, (reminder_id,)).fetchone()

    if not reminder:
        return

    chat_id, text, date_string, repeat_type = reminder

    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"🔔 НАПОМИНАНИЕ!\n\n📝 {text}"
        )

        current_date = datetime.fromisoformat(date_string)

        if repeat_type != "none":
            next_date = next_occurrence(
                current_date,
                repeat_type
            )

            while next_date <= datetime.now(TZ):
                next_date = next_occurrence(
                    next_date,
                    repeat_type
                )

            with connect_db() as conn:
                conn.execute("""
                    UPDATE reminders
                    SET remind_at = ?
                    WHERE id = ?
                """, (next_date.isoformat(), reminder_id))

            schedule_reminder(
                context.application,
                reminder_id,
                next_date
            )

        else:
            with connect_db() as conn:
                conn.execute("""
                    UPDATE reminders
                    SET sent = 1
                    WHERE id = ?
                """, (reminder_id,))

        logger.info("Напоминание отправлено: %s", reminder_id)

    except Exception:
        logger.exception("Ошибка отправки напоминания")


async def restore_reminders(application):
    with connect_db() as conn:
        reminders = conn.execute("""
            SELECT id, remind_at
            FROM reminders
            WHERE sent = 0 AND completed = 0
        """).fetchall()

    for reminder_id, date_string in reminders:
        date = datetime.fromisoformat(date_string)

        schedule_reminder(
            application,
            reminder_id,
            date
        )

    logger.info("Восстановлено задач: %s", len(reminders))


# =====================================
# 7. УТРЕННИЙ ДАЙДЖЕСТ
# =====================================

async def morning_digest(context):
    today = datetime.now(TZ).date()

    start = datetime.combine(today, time.min, tzinfo=TZ)
    end = start + timedelta(days=1)

    with connect_db() as conn:
        users = conn.execute("""
            SELECT user_id, chat_id
            FROM settings
            WHERE digest_enabled = 1
        """).fetchall()

        for user_id, chat_id in users:
            tasks = conn.execute("""
                SELECT text, remind_at, priority
                FROM reminders
                WHERE user_id = ?
                AND sent = 0 AND completed = 0
            """, (user_id,)).fetchall()

            today_tasks = []

            for text, date_string, priority in tasks:
                date = datetime.fromisoformat(date_string)

                if start <= date < end:
                    today_tasks.append(
                        (text, date, priority)
                    )

            if not today_tasks:
                message = (
                    "🌅 Доброе утро!\n\n"
                    "На сегодня запланированных задач нет."
                )
            else:
                message = "🌅 ДОБРОЕ УТРО!\n\nТвои планы на сегодня:\n\n"

                for text, date, priority in sorted(
                    today_tasks,
                    key=lambda x: x[1]
                ):
                    message += (
                        f"{PRIORITIES.get(priority, '🟡')}\n"
                        f"🕒 {date.strftime('%H:%M')}\n"
                        f"📝 {text}\n\n"
                    )

            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=message
                )
            except Exception:
                logger.exception(
                    "Не удалось отправить дайджест пользователю %s",
                    user_id
                )


# =====================================
# 8. СТАТИСТИКА
# =====================================

def get_statistics(user_id):
    with connect_db() as conn:
        active = conn.execute("""
            SELECT COUNT(*) FROM reminders
            WHERE user_id = ?
            AND sent = 0 AND completed = 0
        """, (user_id,)).fetchone()[0]

        completed = conn.execute("""
            SELECT COUNT(*) FROM reminders
            WHERE user_id = ? AND completed = 1
        """, (user_id,)).fetchone()[0]

        total = conn.execute("""
            SELECT COUNT(*) FROM reminders
            WHERE user_id = ?
        """, (user_id,)).fetchone()[0]

    return active, completed, total


# =====================================
# 9. СПИСОК ЗАДАЧ
# =====================================

def make_list(user_id):
    reminders = get_reminders(user_id)

    if not reminders:
        return (
            "📭 Активных задач пока нет.",
            InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "🏠 Главное меню",
                    callback_data="home"
                )
            ]])
        )

    keyboard = []

    for reminder_id, text, date_string, priority, repeat in reminders:
        date = datetime.fromisoformat(date_string)

        button_text = (
            f"{PRIORITIES.get(priority, '🟡')} "
            f"{date.strftime('%d.%m %H:%M')} "
            f"— {text[:18]}"
        )

        keyboard.append([
            InlineKeyboardButton(
                button_text,
                callback_data=f"view:{reminder_id}"
            )
        ])

    keyboard.append([
        InlineKeyboardButton(
            "⬅️ Назад",
            callback_data="home"
        )
    ])

    return "📋 ТВОИ АКТИВНЫЕ ЗАДАЧИ:", InlineKeyboardMarkup(keyboard)


# =====================================
# 10. СТАРТ И ОТМЕНА
# =====================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()

    register_user(
        update.effective_user.id,
        update.effective_chat.id
    )

    await update.message.reply_text(
        "Привет! 👋\n\n"
        "Я твой личный планировщик задач.\n\n"
        "Здесь можно создавать задачи, "
        "настраивать повторы и следить за прогрессом.\n\n"
        "Выбирай действие:",
        reply_markup=MAIN_MENU
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()

    await update.message.reply_text(
        "Действие отменено.",
        reply_markup=MAIN_MENU
    )


# =====================================
# 11. ОБРАБОТКА КНОПОК
# =====================================

async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    data = query.data
    user_id = query.from_user.id

    if data == "home":
        context.user_data.clear()

        await query.edit_message_text("🏠 Главное меню.")

        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text="Выбери действие:",
            reply_markup=MAIN_MENU
        )

    elif data == "my":
        text, keyboard = make_list(user_id)

        await query.edit_message_text(
            text,
            reply_markup=keyboard
        )

    elif data == "stats":
        active, completed, total = get_statistics(user_id)

        await query.edit_message_text(
            "📊 ТВОЯ СТАТИСТИКА\n\n"
            f"📌 Активных задач: {active}\n"
            f"✅ Выполнено: {completed}\n"
            f"📝 Всего создано: {total}\n\n"
            "Продолжай в том же духе!",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "⬅️ Назад",
                    callback_data="home"
                )
            ]])
        )

    elif data.startswith("priority:"):
        priority = data.split(":")[1]

        context.user_data["priority"] = priority
        context.user_data["step"] = "repeat"

        keyboard = [
            [InlineKeyboardButton(
                label,
                callback_data=f"repeat:{key}"
            )]
            for key, label in REPEATS.items()
        ]

        await query.edit_message_text(
            "🔁 Как часто повторять задачу?",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data.startswith("repeat:"):
        repeat = data.split(":")[1]

        remind_at = context.user_data.get("remind_at")
        reminder_text = context.user_data.get("reminder_text")
        priority = context.user_data.get("priority")

        if not all([remind_at, reminder_text, priority]):
            context.user_data.clear()
            await query.edit_message_text(
                "Сессия создания задачи завершилась. Начни заново."
            )
            return

        reminder_id = add_reminder(
            user_id,
            query.message.chat_id,
            reminder_text,
            remind_at,
            priority,
            repeat
        )

        schedule_reminder(
            context.application,
            reminder_id,
            remind_at
        )

        context.user_data.clear()

        await query.edit_message_text(
            "✅ ЗАДАЧА СОЗДАНА!\n\n"
            f"📝 {reminder_text}\n"
            f"📅 {remind_at.strftime('%d.%m.%Y %H:%M')}\n"
            f"🔥 {PRIORITIES[priority]}\n"
            f"🔁 {REPEATS[repeat]}\n"
            "⏰ Напоминание заранее: за 10 минут.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "🏠 Главное меню",
                    callback_data="home"
                )
            ]])
        )

    elif data.startswith("view:"):
        reminder_id = int(data.split(":")[1])
        reminder = get_reminder(reminder_id, user_id)

        if not reminder:
            await query.edit_message_text(
                "Задача не найдена.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(
                        "⬅️ К списку",
                        callback_data="my"
                    )
                ]])
            )
            return

        _, _, text, date_string, priority, repeat, completed = reminder
        date = datetime.fromisoformat(date_string)

        keyboard = [
            [InlineKeyboardButton(
                "✅ Выполнено",
                callback_data=f"done:{reminder_id}"
            )],
            [InlineKeyboardButton(
                "🗑 Удалить",
                callback_data=f"del:{reminder_id}"
            )],
            [InlineKeyboardButton(
                "⬅️ К списку",
                callback_data="my"
            )]
        ]

        await query.edit_message_text(
            f"📝 {text}\n\n"
            f"📅 {date.strftime('%d.%m.%Y %H:%M')}\n"
            f"🔥 {PRIORITIES.get(priority, '🟡')}\n"
            f"🔁 {REPEATS.get(repeat, 'Без повтора')}",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data.startswith("done:"):
        reminder_id = int(data.split(":")[1])

        deleted = complete_reminder(reminder_id, user_id)

        if deleted:
            remove_jobs(context.application, reminder_id)

        await query.edit_message_text(
            "✅ Задача отмечена выполненной!"
            if deleted else "Задача уже отсутствует.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "📋 К моим задачам",
                    callback_data="my"
                )
            ]])
        )

    elif data.startswith("del:"):
        reminder_id = int(data.split(":")[1])

        deleted = delete_reminder(reminder_id, user_id)

        remove_jobs(context.application, reminder_id)

        await query.edit_message_text(
            "🗑 Задача удалена."
            if deleted else "Задача уже отсутствует.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "📋 К моим задачам",
                    callback_data="my"
                )
            ]])
        )

    elif data == "digest":
        with connect_db() as conn:
            current = conn.execute("""
                SELECT digest_enabled FROM settings
                WHERE user_id = ?
            """, (user_id,)).fetchone()

            enabled = 0 if current and current[0] else 1

            conn.execute("""
                UPDATE settings
                SET digest_enabled = ?
                WHERE user_id = ?
            """, (enabled, user_id))

        await query.edit_message_text(
            "🌅 Утренний дайджест включён."
            if enabled else "🌙 Утренний дайджест выключен.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "⬅️ Назад",
                    callback_data="home"
                )
            ]])
        )


# =====================================
# 12. ТЕКСТОВЫЕ СООБЩЕНИЯ
# =====================================

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    user_id = update.effective_user.id

    if text == BACK:
        context.user_data.clear()
        await update.message.reply_text(
            "Главное меню.",
            reply_markup=MAIN_MENU
        )
        return

    if text == "➕ Добавить задачу":
        context.user_data.clear()
        context.user_data["step"] = "text"

        await update.message.reply_text(
            "✏️ Напиши название задачи:",
            reply_markup=ReplyKeyboardMarkup(
                [[BACK]],
                resize_keyboard=True
            )
        )
        return

    if text == "📋 Мои задачи":
        text, keyboard = make_list(user_id)

await update.message.reply_text(
    text,
    reply_markup=keyboard
)
        )
        return

    if text == "📊 Статистика":
        active, completed, total = get_statistics(user_id)

        await update.message.reply_text(
            "📊 ТВОЯ СТАТИСТИКА\n\n"
            f"📌 Активные: {active}\n"
            f"✅ Выполненные: {completed}\n"
            f"📝 Всего создано: {total}",
            reply_markup=MAIN_MENU
        )
        return

    if text == "🌅 Дайджест":
        with connect_db() as conn:
            setting = conn.execute("""
                SELECT digest_enabled FROM settings
                WHERE user_id = ?
            """, (user_id,)).fetchone()

        enabled = bool(setting and setting[0])

        await update.message.reply_text(
            "🌅 Утренний дайджест отправляется каждый день в 08:00.\n\n"
            f"Сейчас: {'включён ✅' if enabled else 'выключен ❌'}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "🔄 Включить / выключить",
                    callback_data="digest"
                )
            ]])
        )
        return

    if text == "⚙️ Настройки":
        await update.message.reply_text(
            "⚙️ НАСТРОЙКИ\n\n"
            f"🌍 Часовой пояс: {TIMEZONE}\n"
            "⏰ Предупреждение: за 10 минут\n"
            "🌅 Дайджест: ежедневно в 08:00",
            reply_markup=MAIN_MENU
        )
        return

    step = context.user_data.get("step")

    if step == "text":
        if not text.strip():
            await update.message.reply_text("Название не может быть пустым.")
            return

        context.user_data["reminder_text"] = text.strip()
        context.user_data["step"] = "datetime"

        await update.message.reply_text(
            "📅 Введи дату и время.\n\n"
            "Формат: ДД.ММ.ГГГГ ЧЧ:ММ\n"
            "Например: 05.12.2026 18:30"
        )
        return

    if step == "datetime":
        try:
            remind_at = datetime.strptime(
                text,
                "%d.%m.%Y %H:%M"
            ).replace(tzinfo=TZ)

        except ValueError:
            await update.message.reply_text(
                "❌ Неверный формат.\n"
                "Пример: 05.12.2026 18:30"
            )
            return

        if remind_at <= datetime.now(TZ):
            await update.message.reply_text(
                "❌ Дата должна быть в будущем."
            )
            return

        context.user_data["remind_at"] = remind_at
        context.user_data["step"] = "priority"

        keyboard = [
            [InlineKeyboardButton(
                label,
                callback_data=f"priority:{key}"
            )]
            for key, label in PRIORITIES.items()
        ]

        await update.message.reply_text(
            "🔥 Выбери приоритет задачи:",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return

    await update.message.reply_text(
        "Используй кнопки главного меню.",
        reply_markup=MAIN_MENU
    )


# =====================================
# 13. ЗАПУСК
# =====================================

async def post_init(application):
    init_db()
    await restore_reminders(application)

    application.job_queue.run_daily(
        morning_digest,
        time=time(8, 0, tzinfo=TZ),
        name="morning_digest"
    )

    logger.info("Все задачи и дайджест запущены.")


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
        CallbackQueryHandler(
            buttons,
            pattern=r"^(home|my|stats|digest|priority:|repeat:|view:\d+|done:\d+|del:\d+)"
        )
    )

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_text
        )
    )

    logger.info("Бот запускается...")

    application.run_polling()


if __name__ == "__main__":
    main()
