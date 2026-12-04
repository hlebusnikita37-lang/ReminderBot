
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

TIMEZONE_NAME = os.getenv(
    "TIMEZONE",
    "Asia/Yekaterinburg"
)

TZ = ZoneInfo(TIMEZONE_NAME)

DB_PATH = Path(
    os.getenv("DB_PATH", "reminders.db")
)

DB_PATH.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)

user_states = {}

# =========================================================
# 2. БАЗА ДАННЫХ
# =========================================================

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:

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
                birth_date TEXT NOT NULL
            )
        """)

        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(reminders)"
            ).fetchall()
        }

        new_columns = {
            "completed": "INTEGER DEFAULT 0",
            "repeat_type": "TEXT DEFAULT 'none'",
            "priority": "TEXT DEFAULT 'medium'",
            "remind_before_minutes": "INTEGER DEFAULT 0",
        }

        for column, definition in new_columns.items():
            if column not in columns:
                conn.execute(
                    f"ALTER TABLE reminders ADD COLUMN {column} {definition}"
                )


# =========================================================
# 3. РАБОТА С ЗАДАЧАМИ
# =========================================================

def add_reminder(
    user_id,
    chat_id,
    text,
    remind_at,
    repeat_type,
    priority,
    advance,
):
    with get_db() as conn:

        cursor = conn.execute("""
            INSERT INTO reminders (
                user_id,
                chat_id,
                text,
                remind_at,
                repeat_type,
                priority,
                remind_before_minutes
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            user_id,
            chat_id,
            text,
            remind_at.isoformat(),
            repeat_type,
            priority,
            advance,
        ))

        return cursor.lastrowid


def get_reminder(reminder_id):
    with get_db() as conn:
        return conn.execute(
            "SELECT * FROM reminders WHERE id = ?",
            (reminder_id,)
        ).fetchone()


def get_user_reminders(user_id):
    with get_db() as conn:
        return conn.execute("""
            SELECT * FROM reminders
            WHERE user_id = ? AND completed = 0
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
            SELECT * FROM reminders
            WHERE id = ? AND user_id = ? AND completed = 0
        """, (reminder_id, user_id)).fetchone()

        if reminder is None:
            return None

        conn.execute("""
            UPDATE reminders
            SET completed = 1
            WHERE id = ?
        """, (reminder_id,))

        return reminder


def get_statistics(user_id):
    with get_db() as conn:

        completed = conn.execute("""
            SELECT COUNT(*) FROM reminders
            WHERE user_id = ? AND completed = 1
        """, (user_id,)).fetchone()[0]

        active = conn.execute("""
            SELECT COUNT(*) FROM reminders
            WHERE user_id = ? AND completed = 0
        """, (user_id,)).fetchone()[0]

        overdue = conn.execute("""
            SELECT COUNT(*) FROM reminders
            WHERE user_id = ?
            AND completed = 0
            AND remind_at < ?
        """, (
            user_id,
            datetime.now(TZ).isoformat()
        )).fetchone()[0]

    return completed, active, overdue


# =========================================================
# 4. ДНИ РОЖДЕНИЯ
# =========================================================

def add_birthday(user_id, chat_id, name, birth_date):
    with get_db() as conn:

        cursor = conn.execute("""
            INSERT INTO birthdays (
                user_id,
                chat_id,
                name,
                birth_date
            )
            VALUES (?, ?, ?, ?)
        """, (
            user_id,
            chat_id,
            name,
            birth_date.strftime("%d.%m.%Y"),
        ))

        return cursor.lastrowid


def get_birthday(birthday_id):
    with get_db() as conn:
        return conn.execute(
            "SELECT * FROM birthdays WHERE id = ?",
            (birthday_id,)
        ).fetchone()


def get_birthdays(user_id):
    with get_db() as conn:
        return conn.execute("""
            SELECT * FROM birthdays
            WHERE user_id = ?
            ORDER BY birth_date
        """, (user_id,)).fetchall()


def delete_birthday(birthday_id, user_id):
    with get_db() as conn:
        cursor = conn.execute("""
            DELETE FROM birthdays
            WHERE id = ? AND user_id = ?
        """, (birthday_id, user_id))

        return cursor.rowcount > 0


def next_birthday_date(birth_date, lead_days):
    now = datetime.now(TZ)

    month = birth_date.month
    day = birth_date.day

    year = now.year

    for _ in range(3):

        try:
            birthday = datetime(
                year,
                month,
                day,
                9,
                0,
                tzinfo=TZ
            )

        except ValueError:
            # Для дня рождения 29 февраля
            birthday = datetime(
                year,
                2,
                28,
                9,
                0,
                tzinfo=TZ
            )

        notification_date = (
            birthday - timedelta(days=lead_days)
        )

        if notification_date > now:
            return notification_date

        year += 1

    return None


def remove_birthday_jobs(job_queue, birthday_id):
    for lead in (7, 3, 1):

        name = f"birthday_{birthday_id}_{lead}"

        for job in job_queue.get_jobs_by_name(name):
            job.schedule_removal()


def schedule_birthday(application, birthday_id):

    birthday = get_birthday(birthday_id)

    if birthday is None:
        return

    job_queue = application.job_queue

    if job_queue is None:
        logger.error("JobQueue недоступен")
        return

    remove_birthday_jobs(job_queue, birthday_id)

    birth_date = datetime.strptime(
        birthday["birth_date"],
        "%d.%m.%Y"
    )

    for lead in (7, 3, 1):

        notification_date = next_birthday_date(
            birth_date,
            lead
        )

        if notification_date is None:
            continue

        delay = max(
            0,
            (notification_date - datetime.now(TZ)).total_seconds()
        )

        job_queue.run_once(
            send_birthday_reminder,
            when=delay,
            data={
                "birthday_id": birthday_id,
                "lead": lead,
            },
            name=f"birthday_{birthday_id}_{lead}",
        )


async def send_birthday_reminder(context):

    data = context.job.data

    birthday_id = data["birthday_id"]
    lead = data["lead"]

    birthday = get_birthday(birthday_id)

    if birthday is None:
        return

    name = birthday["name"]

    messages = {
        7: (
            f"🎂 Через неделю день рождения у {name}!\n\n"
            "Не забудь подготовить подарок и поздравление ❤️"
        ),

        3: (
            f"🎉 До дня рождения {name} осталось 3 дня!\n\n"
            "Самое время подготовиться к празднику!"
        ),

        1: (
            f"🎂 УЖЕ ЗАВТРА ДЕНЬ РОЖДЕНИЯ У {name}!\n\n"
            "Не забудь поздравить и уделить внимание этому дню ❤️"
        ),
    }

    try:

        await context.bot.send_message(
            chat_id=birthday["chat_id"],
            text=messages[lead],
        )

        logger.info(
            "Уведомление о дне рождения %s отправлено",
            name
        )

        # После последнего уведомления текущего года
        # планируем уведомления на следующий год.
        if lead == 1:
            schedule_birthday(
                context.application,
                birthday_id
            )

    except Exception:
        logger.exception(
            "Ошибка отправки уведомления о дне рождения"
        )


async def restore_birthdays(application):

    with get_db() as conn:
        birthdays = conn.execute(
            "SELECT id FROM birthdays"
        ).fetchall()

    for birthday in birthdays:
        schedule_birthday(
            application,
            birthday["id"]
        )

    logger.info(
        "Восстановлено дней рождения: %s",
        len(birthdays)
    )


async def show_birthdays(message, user_id):

    birthdays = get_birthdays(user_id)

    if not birthdays:
        await message.reply_text(
            "🎂 Пока нет сохранённых дней рождения.",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    await message.reply_text(
        "🎂 ТВОИ ДНИ РОЖДЕНИЯ:",
        reply_markup=MAIN_KEYBOARD,
    )

    for birthday in birthdays:

        date = datetime.strptime(
            birthday["birth_date"],
            "%d.%m.%Y"
        )

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "🗑 Удалить",
                    callback_data=f"bdelete:{birthday['id']}"
                )
            ]
        ])

        await message.reply_text(
            f"🎂 {birthday['name']}\n"
            f"📅 {date.strftime('%d.%m.%Y')}\n"
            "🔔 Напоминания: за 7, 3 и 1 день",
            reply_markup=keyboard,
        )


# =========================================================
# 5. ДАТЫ И ПОВТОРЕНИЯ ЗАДАЧ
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

    day = min(
        dt.day,
        calendar.monthrange(year, month)[1]
    )

    return dt.replace(
        year=year,
        month=month,
        day=day
    )


def calculate_next_date(old_date, repeat_type):

    if repeat_type == "daily":
        next_date = old_date + timedelta(days=1)

    elif repeat_type == "weekly":
        next_date = old_date + timedelta(weeks=1)

    elif repeat_type == "monthly":
        next_date = add_month(old_date)

    else:
        return None

    now = datetime.now(TZ)

    while next_date <= now:

        if repeat_type == "daily":
            next_date += timedelta(days=1)

        elif repeat_type == "weekly":
            next_date += timedelta(weeks=1)

        elif repeat_type == "monthly":
            next_date = add_month(next_date)

    return next_date


# =========================================================
# 6. КЛАВИАТУРЫ
# =========================================================

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["➕ Добавить задачу", "📋 Мои задачи"],
        ["🎂 Добавить день рождения", "🎉 Дни рождения"],
        ["📊 Статистика", "☀️ Дайджест"],
        ["❌ Отмена"],
    ],
    resize_keyboard=True,
)


def repeat_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "Без повтора",
                callback_data="repeat:none"
            )
        ],
        [
            InlineKeyboardButton(
                "Каждый день",
                callback_data="repeat:daily"
            )
        ],
        [
            InlineKeyboardButton(
                "Каждую неделю",
                callback_data="repeat:weekly"
            )
        ],
        [
            InlineKeyboardButton(
                "Каждый месяц",
                callback_data="repeat:monthly"
            )
        ],
    ])


def priority_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🟢 Низкий",
                callback_data="priority:low"
            )
        ],
        [
            InlineKeyboardButton(
                "🟡 Средний",
                callback_data="priority:medium"
            )
        ],
        [
            InlineKeyboardButton(
                "🔴 Высокий",
                callback_data="priority:high"
            )
        ],
    ])


def advance_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "Без предупреждения",
                callback_data="advance:0"
            )
        ],
        [
            InlineKeyboardButton(
                "За 5 минут",
                callback_data="advance:5"
            ),
            InlineKeyboardButton(
                "За 10 минут",
                callback_data="advance:10"
            )
        ],
        [
            InlineKeyboardButton(
                "За 30 минут",
                callback_data="advance:30"
            )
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
# 7. ПЛАНИРОВЩИК ЗАДАЧ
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
        logger.error("JobQueue недоступен")
        return

    remove_jobs(job_queue, reminder_id)

    remind_at = parse_datetime(reminder["remind_at"])
    now = datetime.now(TZ)

    job_queue.run_once(
        send_reminder,
        when=max(
            0,
            (remind_at - now).total_seconds()
        ),
        data=reminder_id,
        name=f"reminder_main_{reminder_id}",
    )

    advance = reminder["remind_before_minutes"]

    if advance > 0:

        early_at = remind_at - timedelta(minutes=advance)

        if early_at > now:

            job_queue.run_once(
                send_early_reminder,
                when=(early_at - now).total_seconds(),
                data=reminder_id,
                name=f"reminder_early_{reminder_id}",
            )


async def send_early_reminder(context):

    reminder_id = context.job.data
    reminder = get_reminder(reminder_id)

    if reminder is None:
        return

    if reminder["completed"] or reminder["sent"]:
        return

    try:

        await context.bot.send_message(
            chat_id=reminder["chat_id"],
            text=(
                "⏰ Скоро напоминание!\n\n"
                f"Через {reminder['remind_before_minutes']} мин:\n"
                f"📝 {reminder['text']}"
            ),
        )

    except Exception:
        logger.exception("Ошибка предварительного уведомления")


async def send_reminder(context):

    reminder_id = context.job.data
    reminder = get_reminder(reminder_id)

    if reminder is None:
        return

    if reminder["completed"] or reminder["sent"]:
        return

    priority_names = {
        "low": "🟢 Низкий",
        "medium": "🟡 Средний",
        "high": "🔴 Высокий",
    }

    priority = priority_names.get(
        reminder["priority"],
        "🟡 Средний"
    )

    try:

        await context.bot.send_message(
            chat_id=reminder["chat_id"],
            text=(
                "🔔 НАПОМИНАНИЕ!\n\n"
                f"📝 {reminder['text']}\n"
                f"⭐ Приоритет: {priority}"
            ),
            reply_markup=reminder_keyboard(reminder_id),
        )

        with get_db() as conn:
            conn.execute(
                "UPDATE reminders SET sent = 1 WHERE id = ?",
                (reminder_id,)
            )

        # Повторяющаяся задача создаётся после выполнения
        # пользователем предыдущей задачи.

    except Exception:
        logger.exception("Ошибка отправки напоминания")


async def restore_reminders(application):

    with get_db() as conn:
        reminders = conn.execute("""
            SELECT id FROM reminders
            WHERE completed = 0 AND sent = 0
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


# =========================================================
# 8. УТРЕННИЙ ДАЙДЖЕСТ
# =========================================================

def get_today_reminders(user_id):

    today = datetime.now(TZ).date()

    return [
        reminder
        for reminder in get_user_reminders(user_id)
        if parse_datetime(reminder["remind_at"]).date() == today
    ]


async def show_digest(message, user_id):

    reminders = get_today_reminders(user_id)

    if not reminders:

        await message.reply_text(
            "☀️ На сегодня задач нет!",
            reply_markup=MAIN_KEYBOARD,
        )

        return

    lines = [
        "☀️ ТВОЙ ДАЙДЖЕСТ НА СЕГОДНЯ:\n"
    ]

    for index, reminder in enumerate(reminders, 1):

        dt = parse_datetime(reminder["remind_at"])

        lines.append(
            f"{index}. {dt.strftime('%H:%M')} — "
            f"{reminder['text']}"
        )

    await message.reply_text(
        "\n\n".join(lines),
        reply_markup=MAIN_KEYBOARD,
    )


async def daily_digest(context):

    with get_db() as conn:

        chats = conn.execute("""
            SELECT DISTINCT chat_id
            FROM reminders
            WHERE completed = 0
        """).fetchall()

    today = datetime.now(TZ).date()

    for chat in chats:

        chat_id = chat["chat_id"]

        with get_db() as conn:

            reminders = conn.execute("""
                SELECT * FROM reminders
                WHERE chat_id = ? AND completed = 0
                ORDER BY remind_at
            """, (chat_id,)).fetchall()

        today_reminders = [
            r for r in reminders
            if parse_datetime(r["remind_at"]).date() == today
        ]

        if not today_reminders:
            continue

        lines = [
            "☀️ ДОБРОЕ УТРО!\n"
            "ТВОИ ЗАДАЧИ НА СЕГОДНЯ:\n"
        ]

        for index, reminder in enumerate(today_reminders, 1):

            dt = parse_datetime(reminder["remind_at"])

            lines.append(
                f"{index}. {dt.strftime('%H:%M')} — "
                f"{reminder['text']}"
            )

        try:

            await context.bot.send_message(
                chat_id=chat_id,
                text="\n".join(lines),
            )

        except Exception:
            logger.exception("Ошибка утреннего дайджеста")


# =========================================================
# 9. СПИСОК ЗАДАЧ
# =========================================================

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

    priority_names = {
        "low": "🟢 Низкий",
        "medium": "🟡 Средний",
        "high": "🔴 Высокий",
    }

    repeat_names = {
        "none": "Без повтора",
        "daily": "Каждый день",
        "weekly": "Каждую неделю",
        "monthly": "Каждый месяц",
    }

    for reminder in reminders[:30]:

        dt = parse_datetime(reminder["remind_at"])

        text = (
            f"📝 {reminder['text']}\n"
            f"📅 {dt.strftime('%d.%m.%Y в %H:%M')}\n"
            f"⭐ Приоритет: "
            f"{priority_names.get(reminder['priority'], 'Средний')}\n"
            f"🔁 Повтор: "
            f"{repeat_names.get(reminder['repeat_type'], 'Нет')}\n"
            f"{'🔔 Уведомление отправлено' if reminder['sent'] else '⏳ Ожидает'}"
        )

        await message.reply_text(
            text,
            reply_markup=reminder_keyboard(reminder["id"]),
        )


# =========================================================
# 10. СОЗДАНИЕ ЗАДАЧ
# =========================================================

async def start_creation(message, user_id):

    user_states[user_id] = {
        "step": "text",
        "type": "task",
    }

    await message.reply_text(
        "📝 Напиши, что нужно сделать.\n\n"
        "Например: Подготовиться к контрольной",
        reply_markup=MAIN_KEYBOARD,
    )


# =========================================================
# 11. СОЗДАНИЕ ДНЯ РОЖДЕНИЯ
# =========================================================

async def start_birthday_creation(message, user_id):

    user_states[user_id] = {
        "step": "birthday_name",
        "type": "birthday",
    }

    await message.reply_text(
        "🎂 Добавление дня рождения!\n\n"
        "Напиши имя человека.\n\n"
        "Например: Маша",
        reply_markup=MAIN_KEYBOARD,
    )


# =========================================================
# 12. ОБРАБОТКА ТЕКСТОВЫХ СООБЩЕНИЙ
# =========================================================

async def handle_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    message = update.message
    user_id = update.effective_user.id
    text = message.text.strip()

    if text == "➕ Добавить задачу":
        await start_creation(message, user_id)
        return

    if text == "🎂 Добавить день рождения":
        await start_birthday_creation(message, user_id)
        return

    if text == "🎉 Дни рождения":
        await show_birthdays(message, user_id)
        return

    if text == "📋 Мои задачи":
        await show_tasks(message, user_id)
        return

    if text == "☀️ Дайджест":
        await show_digest(message, user_id)
        return

    if text == "📊 Статистика":

        completed, active, overdue = get_statistics(user_id)

        await message.reply_text(
            "📊 ТВОЯ СТАТИСТИКА\n\n"
            f"✅ Выполнено задач: {completed}\n"
            f"📌 Активных задач: {active}\n"
            f"⚠️ Просроченных задач: {overdue}",
            reply_markup=MAIN_KEYBOARD,
        )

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

    # ------------------------------
    # ДЕНЬ РОЖДЕНИЯ: ИМЯ
    # ------------------------------

    if state["step"] == "birthday_name":

        if len(text) > 100:

            await message.reply_text(
                "Имя слишком длинное. Максимум 100 символов."
            )

            return

        state["name"] = text
        state["step"] = "birthday_date"

        await message.reply_text(
            "📅 Теперь введи дату рождения.\n\n"
            "Формат: ДД.ММ.ГГГГ\n\n"
            "Например: 15.08.2010\n\n"
            "Год нужен для записи, бот будет "
            "поздравлять каждый год."
        )

        return

    # ------------------------------
    # ДЕНЬ РОЖДЕНИЯ: ДАТА
    # ------------------------------

    if state["step"] == "birthday_date":

        try:

            birth_date = datetime.strptime(
                text,
                "%d.%m.%Y"
            )

        except ValueError:

            await message.reply_text(
                "❌ Неправильная дата.\n"
                "Пример: 15.08.2010"
            )

            return

        if birth_date.date() > datetime.now(TZ).date():

            await message.reply_text(
                "Дата рождения не может быть в будущем."
            )

            return

        birthday_id = add_birthday(
            user_id,
            message.chat_id,
            state["name"],
            birth_date,
        )

        schedule_birthday(
            context.application,
            birthday_id,
        )

        user_states.pop(user_id, None)

        await message.reply_text(
            "🎂 День рождения успешно добавлен!\n\n"
            f"👤 Имя: {state['name']}\n"
            f"📅 Дата: {birth_date.strftime('%d.%m.%Y')}\n\n"
            "🔔 Я напомню тебе:\n"
            "• За неделю\n"
            "• За 3 дня\n"
            "• За 1 день\n\n"
            "🎉 Напоминания будут повторяться каждый год!",
            reply_markup=MAIN_KEYBOARD,
        )

        return

    # ------------------------------
    # ОБЫЧНАЯ ЗАДАЧА: ТЕКСТ
    # ------------------------------

    if state["step"] == "text":

        if len(text) > 500:

            await message.reply_text(
                "Слишком длинное название. Максимум 500 символов."
            )

            return

        state["text"] = text
        state["step"] = "datetime"

        await message.reply_text(
            "📅 Теперь напиши дату и время.\n\n"
            "Формат: ДД.ММ.ГГГГ ЧЧ:ММ\n"
            "Например: 10.12.2026 18:30"
        )

        return

    # ------------------------------
    # ОБЫЧНАЯ ЗАДАЧА: ДАТА
    # ------------------------------

    if state["step"] == "datetime":

        try:

            dt = datetime.strptime(
                text,
                "%d.%m.%Y %H:%M"
            ).replace(tzinfo=TZ)

            if dt <= datetime.now(TZ):

                await message.reply_text(
                    "Это время уже прошло. "
                    "Укажи будущую дату."
                )

                return

        except ValueError:

            await message.reply_text(
                "Неправильный формат.\n"
                "Пример: 10.12.2026 18:30"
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
# 13. ОБРАБОТКА INLINE-КНОПОК
# =========================================================

async def handle_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    query = update.callback_query

    await query.answer()

    user_id = query.from_user.id
    data = query.data

    # ------------------------------
    # ПОВТОРЕНИЕ
    # ------------------------------

    if data.startswith("repeat:"):

        state = user_states.get(user_id)

        if not state or state.get("step") != "repeat":
            return

        repeat_type = data.split(":")[1]

        if repeat_type not in (
            "none",
            "daily",
            "weekly",
            "monthly"
        ):
            return

        state["repeat_type"] = repeat_type
        state["step"] = "priority"

        await query.edit_message_text(
            "⭐ Выбери приоритет:",
            reply_markup=priority_keyboard(),
        )

        return

    # ------------------------------
    # ПРИОРИТЕТ
    # ------------------------------

    if data.startswith("priority:"):

        state = user_states.get(user_id)

        if not state or state.get("step") != "priority":
            return

        priority = data.split(":")[1]

        if priority not in ("low", "medium", "high"):
            return

        state["priority"] = priority
        state["step"] = "advance"

        await query.edit_message_text(
            "⏰ Предупредить заранее?",
            reply_markup=advance_keyboard(),
        )

        return

    # ------------------------------
    # ПРЕДУПРЕЖДЕНИЕ
    # ------------------------------

    if data.startswith("advance:"):

        state = user_states.get(user_id)

        if not state or state.get("step") != "advance":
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
            advance,
        )

        schedule_reminder(
            context.application,
            reminder_id,
        )

        user_states.pop(user_id, None)

        await query.edit_message_text(
            "✅ Задача успешно создана!\n\n"
            f"📝 {state['text']}\n"
            f"📅 {state['remind_at'].strftime('%d.%m.%Y в %H:%M')}\n"
            f"🔁 Повтор: {state['repeat_type']}\n"
            f"⏰ Заранее: {advance} мин."
        )

        return

    # ------------------------------
    # ВЫПОЛНЕНИЕ ЗАДАЧИ
    # ------------------------------

    if data.startswith("done:"):

        try:
            reminder_id = int(data.split(":")[1])
        except ValueError:
            return

        reminder = complete_reminder(
            reminder_id,
            user_id,
        )

        if reminder is None:

            await query.edit_message_text(
                "Эта задача уже выполнена или удалена."
            )

            return

        remove_jobs(
            context.application.job_queue,
            reminder_id,
        )

        next_message = ""

        repeat_type = reminder["repeat_type"]

        if repeat_type in ("daily", "weekly", "monthly"):

            old_date = parse_datetime(
                reminder["remind_at"]
            )

            next_date = calculate_next_date(
                old_date,
                repeat_type,
            )

            next_id = add_reminder(
                reminder["user_id"],
                reminder["chat_id"],
                reminder["text"],
                next_date,
                repeat_type,
                reminder["priority"],
                reminder["remind_before_minutes"],
            )

            schedule_reminder(
                context.application,
                next_id,
            )

            next_message = (
                "\n\n🔁 Следующее повторение создано:\n"
                f"{next_date.strftime('%d.%m.%Y в %H:%M')}"
            )

        await query.edit_message_text(
            "✅ Задача отмечена выполненной!"
            + next_message
        )

        return

    # ------------------------------
    # УДАЛЕНИЕ ЗАДАЧИ
    # ------------------------------

    if data.startswith("delete:"):

        try:
            reminder_id = int(data.split(":")[1])
        except ValueError:
            return

        deleted = delete_reminder(
            reminder_id,
            user_id,
        )

        if deleted:

            remove_jobs(
                context.application.job_queue,
                reminder_id,
            )

            await query.edit_message_text(
                "🗑 Задача удалена."
            )

        else:

            await query.edit_message_text(
                "Задача уже удалена."
            )

        return

    # ------------------------------
    # УДАЛЕНИЕ ДНЯ РОЖДЕНИЯ
    # ------------------------------

    if data.startswith("bdelete:"):

        try:
            birthday_id = int(data.split(":")[1])
        except ValueError:
            return

        deleted = delete_birthday(
            birthday_id,
            user_id,
        )

        if deleted:

            remove_birthday_jobs(
                context.application.job_queue,
                birthday_id,
            )

            await query.edit_message_text(
                "🗑 День рождения удалён."
            )

        else:

            await query.edit_message_text(
                "День рождения уже удалён."
            )

        return


# =========================================================
# 14. КОМАНДЫ
# =========================================================

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    user_states.pop(
        update.effective_user.id,
        None
    )

    await update.message.reply_text(
        "👋 Привет! Я твой личный планировщик!\n\n"
        "Мои возможности:\n\n"
        "➕ Создание задач\n"
        "🔁 Повторяющиеся задачи\n"
        "⭐ Приоритеты\n"
        "⏰ Предупреждения заранее\n"
        "☀️ Утренний дайджест\n"
        "📊 Статистика\n"
        "🎂 Дни рождения с ежегодными напоминаниями\n\n"
        "Выбирай действие в меню 👇",
        reply_markup=MAIN_KEYBOARD,
    )


async def cancel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    user_states.pop(
        update.effective_user.id,
        None
    )

    await update.message.reply_text(
        "Создание отменено.",
        reply_markup=MAIN_KEYBOARD,
    )


# =========================================================
# 15. ЗАПУСК
# =========================================================

async def post_init(application):

    init_db()

    await restore_reminders(application)

    await restore_birthdays(application)

    if application.job_queue is None:
        raise RuntimeError(
            'JobQueue не установлен. '
            'Добавь python-telegram-bot[job-queue]==22.8 '
            'в requirements.txt'
        )

    application.job_queue.run_daily(
        daily_digest,
        time=time(
            hour=8,
            minute=0,
            tzinfo=TZ
        ),
        name="daily_digest",
    )

    logger.info(
        "Бот запущен. Часовой пояс: %s",
        TIMEZONE_NAME
    )


def main():

    if not TOKEN:
        raise RuntimeError(
            "Не найден токен бота в переменных окружения."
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
            handle_text
        )
    )

    logger.info("Запускаю Telegram-бота...")

    application.run_polling()


if __name__ == "__main__":
    main()
