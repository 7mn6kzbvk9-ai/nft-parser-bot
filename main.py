import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

# --- НАСТРОЙКИ ИЗ ПЕРЕМЕННЫХ ОКРУЖЕНИЯ ---
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0").strip())

WALLET_ADDRESS = "UQD5xHUqraUnBavUz-l5PEySxw3GVj29zgL5eFCjY7LCkRJ6"
ADMIN_USERNAME = "fr7gment"
SUB_DAYS = 90
SUB_PRICE = "2 TON"

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# --- БАЗА ДАННЫХ (SQLite) ---
DB_PATH = "users.db"


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            sub_until TEXT
        )
        """
    )
    conn.commit()
    conn.close()


def register_user(user_id: int, username: str | None):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT OR IGNORE INTO users (user_id, username, sub_until) VALUES (?, ?, NULL)",
        (user_id, username or "Без юзернейма"),
    )
    if username:
        cur.execute(
            "UPDATE users SET username = ? WHERE user_id = ?",
            (username, user_id),
        )
    conn.commit()
    conn.close()


def has_active_sub(user_id: int) -> tuple[bool, str | None]:
    if user_id == ADMIN_ID:
        return True, "Навсегда (Админ)"
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT sub_until FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    conn.close()
    if not row or not row[0]:
        return False, None
    until_dt = datetime.fromisoformat(row[0])
    if until_dt > datetime.now():
        return True, until_dt.strftime("%d.%m.%Y %H:%M")
    return False, None


def grant_sub(user_id: int, days: int = SUB_DAYS) -> str:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT sub_until FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()

    now = datetime.now()
    if row and row[0]:
        current_until = datetime.fromisoformat(row[0])
        base_date = current_until if current_until > now else now
    else:
        base_date = now

    new_until = base_date + timedelta(days=days)
    cur.execute(
        """
        INSERT INTO users (user_id, username, sub_until)
        VALUES (?, 'Выдано админом', ?)
        ON CONFLICT(user_id) DO UPDATE SET sub_until = excluded.sub_until
        """,
        (user_id, new_until.isoformat()),
    )
    conn.commit()
    conn.close()
    return new_until.strftime("%d.%m.%Y %H:%M")


def revoke_sub(user_id: int):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("UPDATE users SET sub_until = NULL WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()


# --- КЛАВИАТУРЫ ---
def kb_welcome_pay() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"💳 Оплатить подписку ({SUB_PRICE})", callback_data="pay_menu")]
        ]
    )


def kb_payment_details() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Я оплатил", callback_data="paid_confirm")],
            [InlineKeyboardButton(text="🔙 Назад", callback_data="back_start")],
        ]
    )


def kb_write_admin() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"✉️ Написать @{ADMIN_USERNAME}", url=f"https://t.me/{ADMIN_USERNAME}")],
            [InlineKeyboardButton(text="🔙 Вернуться к реквизитам", callback_data="pay_menu")],
        ]
    )


def kb_main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔍 Быстрый поиск", callback_data="menu_quick")],
            [InlineKeyboardButton(text="⚙️ По фильтрам", callback_data="menu_filters")],
            [
                InlineKeyboardButton(text="🚫 Блокировка", callback_data="menu_block"),
                InlineKeyboardButton(text="🔗 Реферальная система", callback_data="menu_ref"),
            ],
            [InlineKeyboardButton(text="👤 Мой профиль / Подписка", callback_data="menu_profile")],
        ]
    )


# --- ТЕКСТЫ ---
TEXT_START_UNPAID = (
    "<b>⚡ Добро пожаловать в лучший парсер NFT-подарков!</b>\n\n"
    "Находи владельцев редких и дорогих NFT-подарков в Telegram за считанные секунды. "
    "Удобная фильтрация, быстрый поиск и стабильная работа 24/7.\n\n"
    "🔒 <b>Доступ к парсеру открывается по подписке:</b>\n"
    f"• Срок действия: <b>3 месяца ({SUB_DAYS} дней)</b>\n"
    f"• Стоимость: <b>{SUB_PRICE}</b>\n\n"
    "Нажмите на кнопку ниже, чтобы перейти к оплате 👇"
)

TEXT_PAY_DETAILS = (
    f"<b>💎 Оформление подписки на 3 месяца ({SUB_PRICE})</b>\n\n"
    f"Переведите ровно <b>{SUB_PRICE}</b> в сети <b>TON</b> на указанный ниже адрес кошелька:\n\n"
    f"<code>{WALLET_ADDRESS}</code>\n"
    "<i>(нажмите на адрес выше, чтобы скопировать его в один клик)</i>\n\n"
    "📌 <b>Инструкция после перевода:</b>\n"
    "1. Сделайте скриншот успешной транзакции или скопируйте её хэш.\n"
    "2. Нажмите кнопку <b>«✅ Я оплатил»</b> ниже.\n"
    f"3. Отправьте чек в личные сообщения <b>@{ADMIN_USERNAME}</b> для моментальной активации доступа."
)

TEXT_PAID_CONFIRM = (
    "<b>⏳ Заявка на проверку оплаты создана!</b>\n\n"
    "Чтобы администратор активировал вашу подписку на <b>3 месяца</b>, перейдите в диалог и отправьте скриншот перевода:\n\n"
    f"👉 <b>@{ADMIN_USERNAME}</b>\n\n"
    "<i>Как только платёж будет проверен, бот пришлёт вам уведомление об открытии доступа.</i>"
)

TEXT_MAIN_MENU = (
    "<b>⚡ Привет! Это лучший парсер NFT-подарков, найдём пушистых?)</b>\n\n"
    "✅ Ваша подписка активна.\n"
    "👇 Выберите действие в меню ниже:"
)


# --- ХЭНДЛЕРЫ ПОЛЬЗОВАТЕЛЕЙ ---
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    user = message.from_user
    register_user(user.id, user.username)
    active, _ = has_active_sub(user.id)

    if active:
        await message.answer(TEXT_MAIN_MENU, reply_markup=kb_main_menu())
    else:
        await message.answer(TEXT_START_UNPAID, reply_markup=kb_welcome_pay())


@dp.callback_query(F.data == "back_start")
async def cb_back_start(callback: types.CallbackQuery):
    await callback.message.edit_text(TEXT_START_UNPAID, reply_markup=kb_welcome_pay())
    await callback.answer()


@dp.callback_query(F.data == "pay_menu")
async def cb_pay_menu(callback: types.CallbackQuery):
    await callback.message.edit_text(TEXT_PAY_DETAILS, reply_markup=kb_payment_details())
    await callback.answer()


@dp.callback_query(F.data == "paid_confirm")
async def cb_paid_confirm(callback: types.CallbackQuery):
    user = callback.from_user
    await callback.message.edit_text(TEXT_PAID_CONFIRM, reply_markup=kb_write_admin())
    await callback.answer("Заявка отправлена администратору!")

    if ADMIN_ID:
        uname = f"@{user.username}" if user.username else "без юзернейма"
        notify_text = (
            "<b>🔔 Новая заявка на проверку оплаты!</b>\n\n"
            f"👤 Пользователь: {uname}\n"
            f"🆔 ID: <code>{user.id}</code>\n\n"
            f"Чтобы выдать подписку на 3 месяца, отправьте боту команду:\n"
            f"<code>/give {user.id}</code>"
        )
        try:
            await bot.send_message(ADMIN_ID, notify_text)
        except Exception as e:
            logging.error(f"Не удалось отправить уведомление админу: {e}")


# --- КНОПКИ ГЛАВНОГО МЕНЮ (С ПРОВЕРКОЙ ПОДПИСКИ) ---
@dp.callback_query(F.data.startswith("menu_"))
async def cb_main_menu_actions(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    active, until_str = has_active_sub(user_id)

    if not active:
        await callback.message.edit_text(
            "❌ <b>Срок вашей подписки истёк или доступ не оплачен.</b>\n\n"
            "Оформите подписку на 3 месяца (2 TON), чтобы пользоваться парсером:",
            reply_markup=kb_welcome_pay(),
        )
        await callback.answer()
        return

    action = callback.data

    if action == "menu_profile":
        await callback.answer()
        await callback.message.answer(
            f"<b>👤 Ваш профиль</b>\n\n"
            f"🆔 Ваш ID: <code>{user_id}</code>\n"
            f"💎 Статус подписки: <b>Активна</b>\n"
            f"⏳ Действует до: <b>{until_str}</b>"
        )
    elif action == "menu_quick":
        await callback.answer("Раздел «Быстрый поиск» готов к подключению логики парсера!", show_alert=True)
    elif action == "menu_filters":
        await callback.answer("Раздел «По фильтрам» готов к подключению логики парсера!", show_alert=True)
    elif action == "menu_block":
        await callback.answer("Раздел «Блокировка» готов к подключению!", show_alert=True)
    elif action == "menu_ref":
        bot_info = await bot.get_me()
        ref_link = f"https://t.me/{bot_info.username}?start={user_id}"
        await callback.answer()
        await callback.message.answer(
            f"<b>🔗 Реферальная система</b>\n\n"
            f"Ваша персональная ссылка для приглашений:\n"
            f"<code>{ref_link}</code>"
        )


# --- АДМИН-КОМАНДЫ ---
@dp.message(Command("give"))
async def cmd_give_sub(message: types.Message, command: CommandObject):
    if message.from_user.id != ADMIN_ID:
        return

    if not command.args or not command.args.strip().isdigit():
        await message.answer("⚠️ Использование: <code>/give 123456789</code> (укажите цифровой ID пользователя)")
        return

    target_id = int(command.args.strip())
    until_str = grant_sub(target_id, SUB_DAYS)

    await message.answer(
        f"✅ Подписка на <b>{SUB_DAYS} дней</b> выдана пользователю <code>{target_id}</code>.\n"
        f"Активна до: <b>{until_str}</b>"
    )

    try:
        await bot.send_message(
            target_id,
            "<b>🎉 Оплата подтверждена!</b>\n\n"
            f"Ваша подписка на <b>3 месяца</b> активирована (до <b>{until_str}</b>).\n"
            "Нажмите /start, чтобы открыть меню парсера!",
        )
    except Exception:
        await message.answer("ℹ️ Доступ выдан в базе, но личное сообщение юзеру отправить не удалось.")


@dp.message(Command("del"))
async def cmd_del_sub(message: types.Message, command: CommandObject):
    if message.from_user.id != ADMIN_ID:
        return

    if not command.args or not command.args.strip().isdigit():
        await message.answer("⚠️ Использование: <code>/del 123456
