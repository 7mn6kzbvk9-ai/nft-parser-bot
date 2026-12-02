import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

# --- НАСТРОЙКИ ---
BOT_TOKEN = "9299103380:AAHFSPfy_GN83AyNIZ5Qm2RebYfmovrTMKo"
ADMIN_ID = 5981570909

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
    active, _ = has_active_sub(callback.from_user.id)
    if active:
        await callback.message.edit_text(TEXT_MAIN_MENU, reply_markup=kb_main_menu())
    else:
        await callback.message.edit_text(TEXT_START_UNPAID, reply_markup=kb_welcome_pay())
    await callback.answer()


@dp.callback_query(F.data == "pay_menu")
async def cb_pay_menu(callback: types.CallbackQuery):
    await callback.message.edit_text(TEXT_PAY_DETAILS, reply_markup=kb_payment_details())
    await callback.answer()


@dp.callback_query(F.data == "paid_confirm")
async def cb_paid_confirm(callback: types.CallbackQuery):
    await callback.message.edit_text(TEXT_PAID_CONFIRM, reply_markup=kb_write_admin())
    await callback.answer()


@dp.callback_query(F.data.startswith("menu_"))
async def cb_menu_sections(callback: types.CallbackQuery):
    active, until_str = has_active_sub(callback.from_user.id)
    if not active:
        await callback.message.edit_text(TEXT_START_UNPAID, reply_markup=kb_welcome_pay())
        await callback.answer("Подписка не активна", show_alert=True)
        return

    if callback.data == "menu_profile":
        text = (
            f"<b>👤 Мой профиль</b>\n\n"
            f"ID: <code>{callback.from_user.id}</code>\n"
            f"Подписка активна до: <b>{until_str}</b>"
        )
    else:
        text = "<b>🛠 Раздел в разработке</b>\n\nФункция скоро будет добавлена."

    await callback.message.edit_text(text, reply_markup=kb_main_menu())
    await callback.answer()


# --- АДМИН-КОМАНДЫ ---
@dp.message(Command("grant"))
async def cmd_grant(message: types.Message, command: CommandObject):
    if message.from_user.id != ADMIN_ID:
        return
    if not command.args:
        await message.answer("Использование: <code>/grant USER_ID [DAYS]</code>")
        return
    parts = command.args.split()
    target_id = int(parts[0])
    days = int(parts[1]) if len(parts) > 1 else SUB_DAYS
    until_str = grant_sub(target_id, days)
    await message.answer(f"✅ Подписка выдана <code>{target_id}</code> до <b>{until_str}</b>.")


@dp.message(Command("revoke"))
async def cmd_revoke(message: types.Message, command: CommandObject):
    if message.from_user.id != ADMIN_ID:
        return
    if not command.args:
        await message.answer("Использование: <code>/revoke USER_ID</code>")
        return
    target_id = int(command.args.split()[0])
    revoke_sub(target_id)
    await message.answer(f"🚫 Подписка у <code>{target_id}</code> отозвана.")


# --- ЗАПУСК ---
async def main():
    init_db()
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
