
import os
import sqlite3
import logging

from pathlib import Path
from datetime import datetime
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
TIMEZONE = os.getenv(
    "TIMEZONE",
    "Asia/Yekaterinburg"
)

DB_PATH = Path(
    os.getenv("DB_PATH", "reminders.db")
)

TZ = ZoneInfo(TIMEZONE)

DB_PATH.parent.mkdir(
    parents=True,
    exist_ok=True
)

if not TOKEN:
    raise ValueError(
        "Не найден BOT_TOKEN в файле .env"
    )


# =====================================
# 2. ЛОГИРОВАНИЕ
# =====================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)

logger = logging.getLogger(__name__)


# =====================================
# 3. КЛАВИАТУРЫ
# =====================================

MAIN_MENU = ReplyKeyboardMarkup(
    [
        ["➕ Добавить напоминание"],
        ["📋 Мои напоминания"],
        ["🗑 Удалить напоминание"],
    ],
    resize_keyboard=True
)

BACK = "⬅️ Назад"


def inline_back(destination="home"):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data=destination
            )
        ]
    ])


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
                sent INTEGER DEFAULT 0
            )
        """)


def add_reminder(
    user_id,
    chat_id,
    text,
    remind_at
):
    with connect_db() as conn:
        cursor = conn.execute(
            """
            INSERT INTO reminders
            (user_id, chat_id, text, remind_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                user_id,
                chat_id,
                text,
                remind_at.isoformat()
            )
        )

        return cursor.lastrowid


def get_reminders(user_id):
    with connect_db() as conn:
        return conn.execute(
            """
            SELECT id, text, remind_at
            FROM reminders
            WHERE user_id = ? AND sent = 0
            ORDER BY remind_at
            """,
            (user_id,)
        ).fetchall()


def get_reminder(reminder_id, user_id):
    with connect_db() as conn:
        return conn.execute(
            """
            SELECT id, chat_id, text, remind_at
            FROM reminders
            WHERE id = ?
            AND user_id = ?
            AND sent = 0
            """,
            (reminder_id, user_id)
        ).fetchone()


def delete_reminder(reminder_id, user_id):
    with connect_db() as conn:
        cursor = conn.execute(
            """
            DELETE FROM reminders
            WHERE id = ?
            AND user_id = ?
            AND sent = 0
            """,
            (reminder_id, user_id)
        )

        return cursor.rowcount > 0


def mark_sent(reminder_id):
    with connect_db() as conn:
        conn.execute(
            """
            UPDATE reminders
            SET sent = 1
            WHERE id = ?
            """,
            (reminder_id,)
        )


# =====================================
# 5. РАБОТА С УВЕДОМЛЕНИЯМИ
# =====================================

async def send_reminder(context):
    reminder_id = context.job.data

    with connect_db() as conn:
        reminder = conn.execute(
            """
            SELECT chat_id, text
            FROM reminders
            WHERE id = ? AND sent = 0
            """,
            (reminder_id,)
        ).fetchone()

    if not reminder:
        return

    chat_id, reminder_text = reminder

    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "🔔 НАПОМИНАНИЕ!\n\n"
                f"{reminder_text}"
            )
        )

        mark_sent(reminder_id)

        logger.info(
            "Отправлено напоминание %s",
            reminder_id
        )

    except Exception:
        logger.exception(
            "Ошибка отправки напоминания %s",
            reminder_id
        )


def schedule_reminder(
    application,
    reminder_id,
    remind_at
):
    seconds = max(
        0,
        (
            remind_at - datetime.now(TZ)
        ).total_seconds()
    )

    application.job_queue.run_once(
        send_reminder,
        when=seconds,
        data=reminder_id,
        name=f"reminder_{reminder_id}"
    )


async def restore_reminders(application):
    """Восстановление напоминаний после перезапуска."""

    with connect_db() as conn:
        reminders = conn.execute(
            """
            SELECT id, remind_at
            FROM reminders
            WHERE sent = 0
            """
        ).fetchall()

    for reminder_id, date_string in reminders:
        remind_at = datetime.fromisoformat(
            date_string
        )

        schedule_reminder(
            application,
            reminder_id,
            remind_at
        )

    logger.info(
        "Восстановлено напоминаний: %s",
        len(reminders)
    )


# =====================================
# 6. ГЛАВНОЕ МЕНЮ
# =====================================

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    context.user_data.clear()

    await update.message.reply_text(
        "Привет! 👋\n\n"
        "Я твой личный бот-напоминалка.\n\n"
        "Выбери нужное действие:",
        reply_markup=MAIN_MENU
    )


async def cancel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    context.user_data.clear()

    await update.message.reply_text(
        "Действие отменено.\n"
        "Ты вернулся в главное меню.",
        reply_markup=MAIN_MENU
    )


# =====================================
# 7. СПИСОК НАПОМИНАНИЙ
# =====================================

def make_list(user_id, delete_mode=False):
    reminders = get_reminders(user_id)

    if not reminders:
        return (
            "📭 У тебя пока нет активных напоминаний.",
            inline_back()
        )

    keyboard = []

    for reminder_id, text, date_string in reminders:

        date = datetime.fromisoformat(
            date_string
        )

        date_text = date.strftime(
            "%d.%m.%Y %H:%M"
        )

        if delete_mode:
            button_text = (
                f"❌ {text[:20]} — {date_text}"
            )

            action = f"del:{reminder_id}"

        else:
            button_text = (
                f"📌 {text[:20]} — {date_text}"
            )

            action = f"view:{reminder_id}"

        keyboard.append([
            InlineKeyboardButton(
                button_text,
                callback_data=action
            )
        ])

    keyboard.append([
        InlineKeyboardButton(
            "⬅️ Назад",
            callback_data="home"
        )
    ])

    title = (
        "🗑 Выбери напоминание для удаления:"
        if delete_mode
        else "📋 Твои напоминания:"
    )

    return title, InlineKeyboardMarkup(keyboard)


async def show_list(
    update,
    delete_mode=False
):
    user_id = update.effective_user.id

    text, keyboard = make_list(
        user_id,
        delete_mode
    )

    await update.message.reply_text(
        text,
        reply_markup=keyboard
    )


# =====================================
# 8. ОБРАБОТКА INLINE-КНОПОК
# =====================================

async def buttons(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer()

    data = query.data
    user_id = query.from_user.id

    # Возврат в главное меню
    if data == "home":

        context.user_data.clear()

        await query.edit_message_text(
            "🏠 Главное меню."
        )

        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text="Выбери нужное действие:",
            reply_markup=MAIN_MENU
        )

    # Мои напоминания
    elif data == "my":

        text, keyboard = make_list(user_id)

        await query.edit_message_text(
            text,
            reply_markup=keyboard
        )

    # Удаление
    elif data == "delete":

        text, keyboard = make_list(
            user_id,
            delete_mode=True
        )

        await query.edit_message_text(
            text,
            reply_markup=keyboard
        )

    # Подробности напоминания
    elif data.startswith("view:"):

        reminder_id = int(
            data.split(":")[1]
        )

        reminder = get_reminder(
            reminder_id,
            user_id
        )

        if not reminder:

            await query.edit_message_text(
                "Напоминание уже отсутствует.",
                reply_markup=inline_back("my")
            )

            return

        _, _, reminder_text, date_string = reminder

        date = datetime.fromisoformat(
            date_string
        )

        await query.edit_message_text(
            f"📌 {reminder_text}\n\n"
            f"📅 {date.strftime('%d.%m.%Y')}\n"
            f"🕒 {date.strftime('%H:%M')}",

            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "🗑 Удалить",
                        callback_data=f"del:{reminder_id}"
                    )
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ К списку",
                        callback_data="my"
                    )
                ]
            ])
        )

    # Подтверждение удаления
    elif data.startswith("del:"):

        reminder_id = int(
            data.split(":")[1]
        )

        deleted = delete_reminder(
            reminder_id,
            user_id
        )

        # Отменяем запланированное уведомление
        job_name = f"reminder_{reminder_id}"

        jobs = context.job_queue.get_jobs_by_name(
            job_name
        )

        for job in jobs:
            job.schedule_removal()

        message = (
            "✅ Напоминание удалено."
            if deleted
            else "Напоминание уже отсутствует."
        )

        await query.edit_message_text(
            message,
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "🗑 К списку удаления",
                        callback_data="delete"
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🏠 Главное меню",
                        callback_data="home"
                    )
                ]
            ])
        )


# =====================================
# 9. ОБРАБОТКА ТЕКСТОВЫХ СООБЩЕНИЙ
# =====================================

async def handle_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    text = update.message.text
    user_id = update.effective_user.id

    # Кнопка назад
    if text == BACK:

        context.user_data.clear()

        await update.message.reply_text(
            "Ты вернулся в главное меню.",
            reply_markup=MAIN_MENU
        )

        return

    # Добавить напоминание
    if text == "➕ Добавить напоминание":

        context.user_data.clear()

        context.user_data["step"] = "text"

        await update.message.reply_text(
            "✏️ Напиши текст напоминания.\n\n"
            "Например: Сделать домашнее задание",

            reply_markup=ReplyKeyboardMarkup(
                [[BACK]],
                resize_keyboard=True
            )
        )

        return

    # Мои напоминания
    if text == "📋 Мои напоминания":

        context.user_data.clear()

        await show_list(update)

        return

    # Удалить напоминание
    if text == "🗑 Удалить напоминание":

        context.user_data.clear()

        await show_list(
            update,
            delete_mode=True
        )

        return

    step = context.user_data.get("step")

    # Получаем текст напоминания
    if step == "text":

        if not text.strip():

            await update.message.reply_text(
                "Текст не должен быть пустым."
            )

            return

        context.user_data["reminder_text"] = (
            text.strip()
        )

        context.user_data["step"] = "datetime"

        await update.message.reply_text(
            "📅 Теперь введи дату и время.\n\n"
            "Формат:\n"
            "ДД.ММ.ГГГГ ЧЧ:ММ\n\n"
            "Пример:\n"
            "05.12.2026 18:30\n\n"
            "Введи дату и время:"
        )

        return

    # Получаем дату и время
    if step == "datetime":

        try:

            remind_at = datetime.strptime(
                text,
                "%d.%m.%Y %H:%M"
            ).replace(tzinfo=TZ)

        except ValueError:

            await update.message.reply_text(
                "❌ Неправильный формат даты.\n\n"
                "Пример: 05.12.2026 18:30"
            )

            return

        if remind_at <= datetime.now(TZ):

            await update.message.reply_text(
                "❌ Эта дата уже прошла.\n"
                "Введи будущую дату и время."
            )

            return

        reminder_text = context.user_data[
            "reminder_text"
        ]

        reminder_id = add_reminder(
            user_id,
            update.effective_chat.id,
            reminder_text,
            remind_at
        )

        schedule_reminder(
            context.application,
            reminder_id,
            remind_at
        )

        context.user_data.clear()

        await update.message.reply_text(
            "✅ Напоминание успешно добавлено!\n\n"
            f"📝 {reminder_text}\n"
            f"📅 {remind_at.strftime('%d.%m.%Y')}\n"
            f"🕒 {remind_at.strftime('%H:%M')}",

            reply_markup=MAIN_MENU
        )

        return

    await update.message.reply_text(
        "Используй кнопки главного меню.",
        reply_markup=MAIN_MENU
    )


# =====================================
# 10. ЗАПУСК ПРИЛОЖЕНИЯ
# =====================================

async def post_init(application):

    init_db()

    await restore_reminders(application)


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
            pattern=r"^(home|my|delete|view:\d+|del:\d+)$"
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
