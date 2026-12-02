import asyncio
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

try:
    from kurigram import Client, raw
    from kurigram.errors import FloodWait
    HAS_KURIGRAM = True
except ImportError:
    HAS_KURIGRAM = False

# --- НАСТРОЙКИ ---
BOT_TOKEN = "9299103380:AAHFSPfy_GN83AyNIZ5Qm2RebYfmovrTMKo"
ADMIN_ID = 5981570909

WALLET_ADDRESS = "UQD5xHUqraUnBavUz-l5PEySxw3GVj29zgL5eFCjY7LCkRJ6"
ADMIN_USERNAME = "fr7gment"
SUB_DAYS = 90
SUB_PRICE = "2 TON"
PAGE_SIZE = 10

# Переменные для парсера через kurigram
TG_API_ID = int(os.getenv("TG_API_ID", "0") or "0")
TG_API_HASH = os.getenv("TG_API_HASH", "").strip()
TG_SESSION_STRING = os.getenv("TG_SESSION_STRING", "").strip()

QUICK_SEARCH_MODES = {
    "easy": {
        "title": "🟢 Лёгкий поиск",
        "min_ton": 5.0,
        "max_ton": 10.0,
    },
    "medium": {
        "title": "🟡 Средний поиск",
        "min_ton": 10.0,
        "max_ton": 30.0,
    },
    "hard": {
        "title": "🔴 Сложный поиск",
        "min_ton": 30.0,
        "max_ton": 120.0,
    },
}

# Базовые ориентиры цен по названиям коллекций (в TON), если точная цена не пришла в объекте подарка
COLLECTION_BASE_PRICES = {
    "lolpop": 6.2,
    "lushbouquet": 7.4,
    "cookieheart": 8.1,
    "toybear": 9.2,
    "signetring": 17.5,
    "eternalrose": 22.0,
    "vintagecigar": 26.5,
    "preciouspeach": 55.0,
    "plushpepe": 85.0,
    "durovscap": 105.0,
}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

DATA_DIR = "/data" if os.path.isdir("/data") else "."
DB_PATH = os.path.join(DATA_DIR, "users.db")


class AdminStates(StatesGroup):
    waiting_grant_input = State()
    waiting_revoke_id = State()
    waiting_ban_id = State()
    waiting_unban_id = State()
    waiting_create_promo = State()
    waiting_add_target = State()


class UserStates(StatesGroup):
    waiting_promo_code = State()


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            sub_until TEXT,
            is_banned INTEGER DEFAULT 0
        )
        """
    )
    cols = [row[1] for row in cur.execute("PRAGMA table_info(users)").fetchall()]
    if "is_banned" not in cols:
        cur.execute("ALTER TABLE users ADD COLUMN is_banned INTEGER DEFAULT 0")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS promocodes (
            code TEXT PRIMARY KEY,
            days INTEGER NOT NULL,
            uses_left INTEGER DEFAULT 1
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS promo_activations (
            user_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            PRIMARY KEY (user_id, code)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS parsed_targets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            gift_name TEXT NOT NULL,
            price_ton REAL NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()


def register_user(user_id: int, username: str | None):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT OR IGNORE INTO users (user_id, username, sub_until, is_banned) VALUES (?, ?, NULL, 0)",
        (user_id, username or "Без юзернейма"),
    )
    if username:
        cur.execute(
            "UPDATE users SET username = ? WHERE user_id = ?",
            (username, user_id),
        )
    conn.commit()
    conn.close()


def is_user_banned(user_id: int) -> bool:
    if user_id == ADMIN_ID:
        return False
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT is_banned FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    conn.close()
    return bool(row and row[0] == 1)


def set_user_ban(user_id: int, banned: bool):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO users (user_id, username, sub_until, is_banned)
        VALUES (?, 'Пользователь', NULL, ?)
        ON CONFLICT(user_id) DO UPDATE SET is_banned = excluded.is_banned
        """,
        (user_id, 1 if banned else 0),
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
        INSERT INTO users (user_id, username, sub_until, is_banned)
        VALUES (?, 'Выдано админом', ?, 0)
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


def create_promocode(code: str, days: int, uses_left: int = 100) -> str:
    clean_code = code.strip().upper()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO promocodes (code, days, uses_left)
        VALUES (?, ?, ?)
        ON CONFLICT(code) DO UPDATE SET days = excluded.days, uses_left = excluded.uses_left
        """,
        (clean_code, days, uses_left),
    )
    conn.commit()
    conn.close()
    return clean_code


def apply_promocode(user_id: int, code: str) -> tuple[bool, str]:
    clean_code = code.strip().upper()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute("SELECT days, uses_left FROM promocodes WHERE code = ?", (clean_code,))
    promo = cur.fetchone()
    if not promo:
        conn.close()
        return False, "❌ Промокод не найден."

    days, uses_left = promo
    if uses_left <= 0:
        conn.close()
        return False, "❌ Лимит активаций этого промокода исчерпан."

    cur.execute(
        "SELECT 1 FROM promo_activations WHERE user_id = ? AND code = ?",
        (user_id, clean_code),
    )
    if cur.fetchone():
        conn.close()
        return False, "❌ Вы уже активировали этот промокод."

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
        INSERT INTO users (user_id, username, sub_until, is_banned)
        VALUES (?, 'По промокоду', ?, 0)
        ON CONFLICT(user_id) DO UPDATE SET sub_until = excluded.sub_until
        """,
        (user_id, new_until.isoformat()),
    )
    cur.execute(
        "UPDATE promocodes SET uses_left = uses_left - 1 WHERE code = ?",
        (clean_code,),
    )
    cur.execute(
        "INSERT INTO promo_activations (user_id, code) VALUES (?, ?)",
        (user_id, clean_code),
    )
    conn.commit()
    conn.close()
    return True, f"✅ Промокод <code>{clean_code}</code> активирован! Подписка продлена до <b>{new_until.strftime('%d.%m.%Y %H:%M')}</b>."


def list_promocodes() -> list[tuple[str, int, int]]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    rows = cur.execute("SELECT code, days, uses_left FROM promocodes ORDER BY code").fetchall()
    conn.close()
    return rows


def add_parsed_target(username: str, gift_name: str, price_ton: float):
    clean_user = username.strip()
    if clean_user and not clean_user.startswith("@"):
        clean_user = f"@{clean_user}"
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO parsed_targets (username, gift_name, price_ton) VALUES (?, ?, ?)",
        (clean_user, gift_name.strip(), float(price_ton)),
    )
    conn.commit()
    conn.close()


def save_targets_bulk(items: list[tuple[str, str, float]]):
    if not items:
        return
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    for uname, gift_name, price_ton in items:
        clean_u = uname.strip().lstrip("@")
        if not re.match(r"^[A-Za-z0-9_]{4,}$", clean_u):
            continue
        gift_clean = gift_name.strip()
        exists = cur.execute(
            "SELECT 1 FROM parsed_targets WHERE username = ? AND gift_name = ?",
            (f"@{clean_u}", gift_clean),
        ).fetchone()
        if not exists:
            cur.execute(
                "INSERT INTO parsed_targets (username, gift_name, price_ton) VALUES (?, ?, ?)",
                (f"@{clean_u}", gift_clean, float(price_ton)),
            )
    conn.commit()
    conn.close()


def get_targets_batch(
    min_ton: float, max_ton: float, offset: int = 0, limit: int = PAGE_SIZE
) -> tuple[list[tuple[str, str, float]], int]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    total = cur.execute(
        "SELECT COUNT(*) FROM parsed_targets WHERE price_ton >= ? AND price_ton <= ?",
        (min_ton, max_ton),
    ).fetchone()[0]
    rows = cur.execute(
        """
        SELECT username, gift_name, price_ton
        FROM parsed_targets
        WHERE price_ton >= ? AND price_ton <= ?
        ORDER BY price_ton ASC, id DESC
        LIMIT ? OFFSET ?
        """,
        (min_ton, max_ton, limit, offset),
    ).fetchall()
    conn.close()
    return rows[:limit], total


def _make_slug(gift_name: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9-]+", "", gift_name.strip().replace(" ", "-").replace("#", "-"))
    clean = re.sub(r"-{2,}", "-", clean).strip("-")
    return clean or "LushBouquet-25029"


def _estimate_price_ton(gift_title: str, raw_obj) -> float:
    for attr in ("resale_ton_amount", "price_ton", "value_ton", "star_count"):
        val = getattr(raw_obj, attr, None)
        if isinstance(val, (int, float)) and val > 0:
            if attr == "star_count":
                return round(float(val) * 0.013, 2)
            return round(float(val), 2)

    low_title = re.sub(r"[^a-z]+", "", gift_title.lower())
    for key, base_p in COLLECTION_BASE_PRICES.items():
        if key in low_title:
            return base_p
    return 7.5


def _extract_gifts_from_raw(res) -> list[tuple[str, str, float]]:
    found: list[tuple[str, str, float]] = []
    users_map = {}
    for u in getattr(res, "users", []) or []:
        u_id = getattr(u, "id", None)
        u_name = getattr(u, "username", None)
        if u_id and u_name:
            users_map[u_id] = u_name

    gifts = getattr(res, "gifts", []) or []
    for g in gifts:
        slug = getattr(g, "slug", None)
        title = getattr(g, "title", None) or "Gift"
        num = getattr(g, "num", None)
        gift_slug = _make_slug(slug or (f"{title}-{num}" if num is not None else title))

        owner_uname = None
        owner_id = getattr(g, "owner_id", None)
        if owner_id and owner_id in users_map:
            owner_uname = users_map[owner_id]

        if not owner_uname:
            owner_peer = getattr(g, "owner", None)
            p_user_id = getattr(owner_peer, "user_id", None)
            if p_user_id and p_user_id in users_map:
                owner_uname = users_map[p_user_id]

        if owner_uname:
            price_val = _estimate_price_ton(gift_slug, g)
            found.append((f"@{owner_uname}", gift_slug, price_val))
    return found


async def background_kurigram_parser():
    """Фоновый парсер через сессию kurigram, наполняющий базу parsed_targets."""
    if not HAS_KURIGRAM:
        logging.warning("[KURIGRAM] Библиотека kurigram не установлена.")
        return
    if not (TG_API_ID and TG_API_HASH and TG_SESSION_STRING):
        logging.warning("[KURIGRAM] Не заданы TG_API_ID / TG_API_HASH / TG_SESSION_STRING.")
        return

    client = Client(
        name="nft_parser_worker",
        api_id=TG_API_ID,
        api_hash=TG_API_HASH,
        session_string=TG_SESSION_STRING,
        in_memory=True,
    )

    try:
        await client.start()
        logging.info("[KURIGRAM] Сессия успешно запущена.")
        offset_token = ""
        while True:
            try:
                if hasattr(raw.functions.payments, "GetSavedStarGifts"):
                    req = raw.functions.payments.GetSavedStarGifts(
                        peer=raw.types.InputPeerSelf(),
                        offset=offset_token,
                        limit=50,
                    )
                    res = await client.invoke(req)
                    items = _extract_gifts_from_raw(res)
                    if items:
                        save_targets_bulk(items)
                        logging.info(f"[KURIGRAM] Добавлено в базу записей: {len(items)}")
                    next_off = getattr(res, "next_offset", None)
                    offset_token = next_off if isinstance(next_off, str) else ""
            except FloodWait as fw:
                await asyncio.sleep(int(getattr(fw, "value", 15)) + 2)
            except Exception as e:
                logging.warning(f"[KURIGRAM] Цикл парсинга: {e}")

            await asyncio.sleep(10)
    except Exception as e:
        logging.error(f"[KURIGRAM] Ошибка запуска клиента: {e}")
    finally:
        try:
            await client.stop()
        except Exception:
            pass


# --- КЛАВИАТУРЫ ---
def kb_welcome_pay() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"💳 Купить подписку ({SUB_PRICE})", callback_data="pay_menu")],
            [InlineKeyboardButton(text="🎟 Ввести промокод", callback_data="enter_promo")],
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
            [
                InlineKeyboardButton(text="👤 Мой профиль / Подписка", callback_data="menu_profile"),
                InlineKeyboardButton(text="🎟 Промокод", callback_data="enter_promo"),
            ],
        ]
    )


def kb_quick_search_levels() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🟢 Лёгкий (5–10 TON)", callback_data="qs_page:easy:0")],
            [InlineKeyboardButton(text="🟡 Средний (10–30 TON)", callback_data="qs_page:medium:0")],
            [InlineKeyboardButton(text="🔴 Сложный (30–120 TON)", callback_data="qs_page:hard:0")],
            [InlineKeyboardButton(text="← Вернуться в меню", callback_data="back_start")],
        ]
    )


def kb_search_results(mode_key: str, offset: int, total: int) -> InlineKeyboardMarkup:
    rows_kb = [
        [InlineKeyboardButton(text="🔄 Заново", callback_data=f"qs_page:{mode_key}:0")],
        [InlineKeyboardButton(text="← Вернуться в меню", callback_data="back_start")],
    ]
    if offset + PAGE_SIZE < total:
        rows_kb.append(
            [
                InlineKeyboardButton(
                    text="➡️ Вперёд",
                    callback_data=f"qs_page:{mode_key}:{offset + PAGE_SIZE}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows_kb)


def kb_admin_panel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="➕ Выдать подписку", callback_data="adm_grant"),
                InlineKeyboardButton(text="➖ Забрать подписку", callback_data="adm_revoke"),
            ],
            [
                InlineKeyboardButton(text="🔨 Заблокировать", callback_data="adm_ban"),
                InlineKeyboardButton(text="🔓 Разблокировать", callback_data="adm_unban"),
            ],
            [
                InlineKeyboardButton(text="🎟 Создать промокод", callback_data="adm_promo_create"),
                InlineKeyboardButton(text="📋 Список промокодов", callback_data="adm_promo_list"),
            ],
            [InlineKeyboardButton(text="📥 Добавить цель в базу", callback_data="adm_add_target")],
        ]
    )


def kb_admin_cancel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 В админ-панель", callback_data="adm_back")]]
    )


# --- ТЕКСТЫ ---
TEXT_BANNED = "<b>🚫 Ваш доступ к боту заблокирован.</b>"

TEXT_NO_SUB_SECTION = (
    "<b>🔒 Для доступа к этому разделу нужна подписка!</b>\n\n"
    "Купите подписку, чтобы открывать быстрый поиск, фильтры и остальные функции парсера.\n"
    f"• Срок: <b>{SUB_DAYS} дней</b>\n"
    f"• Цена: <b>{SUB_PRICE}</b>"
)

TEXT_START_UNPAID = (
    "<b>⚡ Добро пожаловать в лучший парсер NFT-подарков!</b>\n\n"
    "Находи владельцев редких и дорогих NFT-подарков в Telegram за считанные секунды. "
    "Удобная фильтрация, быстрый поиск и стабильная работа 24/7.\n\n"
    "🔒 <b>Доступ к парсеру открывается по подписке:</b>\n"
    f"• Срок действия: <b>3 месяца ({SUB_DAYS} дней)</b>\n"
    f"• Стоимость: <b>{SUB_PRICE}</b>\n\n"
    "Купите подписку или активируйте промокод 👇"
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


def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


async def check_blocked_message(message: types.Message) -> bool:
    if is_user_banned(message.from_user.id):
        await message.answer(TEXT_BANNED)
        return True
    return False


async def check_blocked_callback(callback: types.CallbackQuery) -> bool:
    if is_user_banned(callback.from_user.id):
        await callback.answer("Вы заблокированы", show_alert=True)
        await callback.message.answer(TEXT_BANNED)
        return True
    return False


# --- ХЭНДЛЕРЫ ПОЛЬЗОВАТЕЛЕЙ ---
@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    user = message.from_user
    register_user(user.id, user.username)
    if await check_blocked_message(message):
        return

    active, _ = has_active_sub(user.id)
    if active:
        await message.answer(TEXT_MAIN_MENU, reply_markup=kb_main_menu())
    else:
        await message.answer(TEXT_START_UNPAID, reply_markup=kb_welcome_pay())


@dp.message(Command("promo"))
async def cmd_promo(message: types.Message, command: CommandObject, state: FSMContext):
    register_user(message.from_user.id, message.from_user.username)
    if await check_blocked_message(message):
        return

    if not command.args:
        await state.set_state(UserStates.waiting_promo_code)
        await message.answer("🎟 Введите промокод одним сообщением:")
        return

    ok, reply_text = apply_promocode(message.from_user.id, command.args)
    await message.answer(reply_text, reply_markup=kb_main_menu() if ok else kb_welcome_pay())


@dp.callback_query(F.data == "enter_promo")
async def cb_enter_promo(callback: types.CallbackQuery, state: FSMContext):
    if await check_blocked_callback(callback):
        return
    await state.set_state(UserStates.waiting_promo_code)
    await callback.message.answer("🎟 Введите промокод одним сообщением:")
    await callback.answer()


@dp.message(UserStates.waiting_promo_code)
async def process_user_promo(message: types.Message, state: FSMContext):
    if await check_blocked_message(message):
        await state.clear()
        return
    ok, reply_text = apply_promocode(message.from_user.id, message.text or "")
    await state.clear()
    await message.answer(reply_text, reply_markup=kb_main_menu() if ok else kb_welcome_pay())


@dp.callback_query(F.data == "back_start")
async def cb_back_start(callback: types.CallbackQuery):
    if await check_blocked_callback(callback):
        return
    active, _ = has_active_sub(callback.from_user.id)
    if active:
        await callback.message.edit_text(TEXT_MAIN_MENU, reply_markup=kb_main_menu())
    else:
        await callback.message.edit_text(TEXT_START_UNPAID, reply_markup=kb_welcome_pay())
    await callback.answer()


@dp.callback_query(F.data == "pay_menu")
async def cb_pay_menu(callback: types.CallbackQuery):
    if await check_blocked_callback(callback):
        return
    await callback.message.edit_text(TEXT_PAY_DETAILS, reply_markup=kb_payment_details())
    await callback.answer()


@dp.callback_query(F.data == "paid_confirm")
async def cb_paid_confirm(callback: types.CallbackQuery):
    if await check_blocked_callback(callback):
        return
    await callback.message.edit_text(TEXT_PAID_CONFIRM, reply_markup=kb_write_admin())
    await callback.answer()


@dp.callback_query(F.data.startswith("menu_"))
async def cb_menu_sections(callback: types.CallbackQuery):
    if await check_blocked_callback(callback):
        return

    active, until_str = has_active_sub(callback.from_user.id)
    if not active:
        await callback.answer("Нужна подписка", show_alert=True)
        await callback.message.answer(TEXT_NO_SUB_SECTION, reply_markup=kb_welcome_pay())
        return

    if callback.data == "menu_quick":
        text = (
            "<b>🔍 Быстрый поиск</b>\n\n"
            "Выберите режим поиска:\n"
            "• <b>Лёгкий:</b> 5–10 TON\n"
            "• <b>Средний:</b> 10–30 TON\n"
            "• <b>Сложный:</b> 30–120 TON"
        )
        await callback.message.edit_text(text, reply_markup=kb_quick_search_levels())
        await callback.answer()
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


@dp.callback_query(F.data.startswith("qs_page:"))
async def cb_quick_search_page(callback: types.CallbackQuery):
    if await check_blocked_callback(callback):
        return

    active, _ = has_active_sub(callback.from_user.id)
    if not active:
        await callback.answer("Нужна подписка", show_alert=True)
        await callback.message.answer(TEXT_NO_SUB_SECTION, reply_markup=kb_welcome_pay())
        return

    _, mode_key, offset_str = callback.data.split(":")
    offset = int(offset_str)
    cfg = QUICK_SEARCH_MODES.get(mode_key)
    if not cfg:
        await callback.answer()
        return

    rows, total = get_targets_batch(cfg["min_ton"], cfg["max_ton"], offset=offset, limit=PAGE_SIZE)
    if not rows:
        await callback.answer("В базе пока пусто для этого диапазона", show_alert=True)
        return

    lines = []
    preview_url = None
    batch = rows[:PAGE_SIZE]
    for idx, (uname, gift, _) in enumerate(batch):
        clean_u = uname.lstrip("@")
        slug = _make_slug(gift)
        nft_url = f"https://t.me/nft/{slug}"
        chat_url = f"https://t.me/{clean_u}"
        if idx == len(batch) - 1:
            preview_url = nft_url
        lines.append(
            f'🔍 <a href="{nft_url}">LINK NFT</a> | @{clean_u} | <a href="{chat_url}">Написать</a>'
        )

    text = (
        f"🔍 <b>Найдено подарков: {total} шт.</b>\n\n"
        + "\n".join(lines)
        + (f"\n\n{preview_url}" if preview_url else "")
    )
    await callback.message.edit_text(
        text,
        reply_markup=kb_search_results(mode_key, offset, total),
        disable_web_page_preview=False,
    )
    await callback.answer()


# --- СКРЫТАЯ АДМИН-ПАНЕЛЬ И КОМАНДЫ ---
@dp.message(Command("admin"))
async def cmd_admin(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(
        f"<b>🛡 Админ-панель</b>\n\nБаза данных: <code>{DB_PATH}</code>\nВыберите действие:",
        reply_markup=kb_admin_panel(),
    )


@dp.callback_query(F.data == "adm_back")
async def cb_adm_back(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.clear()
    await callback.message.edit_text(
        f"<b>🛡 Админ-панель</b>\n\nБаза данных: <code>{DB_PATH}</code>\nВыберите действие:",
        reply_markup=kb_admin_panel(),
    )
    await callback.answer()


@dp.callback_query(F.data == "adm_grant")
async def cb_adm_grant(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_grant_input)
    await callback.message.edit_text(
        f"Отправь <code>USER_ID</code> или <code>USER_ID ДНИ</code> (по умолчанию {SUB_DAYS} дней):",
        reply_markup=kb_admin_cancel(),
    )
    await callback.answer()


@dp.message(AdminStates.waiting_grant_input)
async def process_adm_grant(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        parts = (message.text or "").strip().split()
        target_id = int(parts[0])
        days = int(parts[1]) if len(parts) > 1 else SUB_DAYS
        until_str = grant_sub(target_id, days)
        await state.clear()
        await message.answer(
            f"✅ Подписка выдана <code>{target_id}</code> на {days} дн. (до <b>{until_str}</b>).",
            reply_markup=kb_admin_panel(),
        )
    except Exception:
        await message.answer("Формат: <code>123456789 30</code>", reply_markup=kb_admin_cancel())


@dp.callback_query(F.data == "adm_revoke")
async def cb_adm_revoke(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_revoke_id)
    await callback.message.edit_text(
        "Отправь <code>USER_ID</code>, у которого нужно забрать подписку:",
        reply_markup=kb_admin_cancel(),
    )
    await callback.answer()


@dp.message(AdminStates.waiting_revoke_id)
async def process_adm_revoke(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        target_id = int((message.text or "").strip())
        revoke_sub(target_id)
        await state.clear()
        await message.answer(
            f"🚫 Подписка у <code>{target_id}</code> отозвана.",
            reply_markup=kb_admin_panel(),
        )
    except Exception:
        await message.answer("Нужен числовой <code>USER_ID</code>.", reply_markup=kb_admin_cancel())


@dp.callback_query(F.data == "adm_ban")
async def cb_adm_ban(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_ban_id)
    await callback.message.edit_text(
        "Отправь <code>USER_ID</code> для блокировки:",
        reply_markup=kb_admin_cancel(),
    )
    await callback.answer()


@dp.message(AdminStates.waiting_ban_id)
async def process_adm_ban(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        target_id = int((message.text or "").strip())
        set_user_ban(target_id, True)
        await state.clear()
        await message.answer(
            f"🔨 Пользователь <code>{target_id}</code> заблокирован.",
            reply_markup=kb_admin_panel(),
        )
    except Exception:
        await message.answer("Нужен числовой <code>USER_ID</code>.", reply_markup=kb_admin_cancel())


@dp.callback_query(F.data == "adm_unban")
async def cb_adm_unban(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_unban_id)
    await callback.message.edit_text(
        "Отправь <code>USER_ID</code> для разблокировки:",
        reply_markup=kb_admin_cancel(),
    )
    await callback.answer()


@dp.message(AdminStates.waiting_unban_id)
async def process_adm_unban(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        target_id = int((message.text or "").strip())
        set_user_ban(target_id, False)
        await state.clear()
        await message.answer(
            f"🔓 Пользователь <code>{target_id}</code> разблокирован.",
            reply_markup=kb_admin_panel(),
        )
    except Exception:
        await message.answer("Нужен числовой <code>USER_ID</code>.", reply_markup=kb_admin_cancel())


@dp.callback_query(F.data == "adm_promo_create")
async def cb_adm_promo_create(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_create_promo)
    await callback.message.edit_text(
        "Отправь промокод в формате:\n<code>КОД ДНИ [ЛИМИТ_АКТИВАЦИЙ]</code>\nНапример: <code>VIP30 30 50</code>",
        reply_markup=kb_admin_cancel(),
    )
    await callback.answer()


@dp.message(AdminStates.waiting_create_promo)
async def process_adm_promo_create(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        parts = (message.text or "").strip().split()
        code = parts[0]
        days = int(parts[1])
        uses_left = int(parts[2]) if len(parts) > 2 else 100
        saved_code = create_promocode(code, days, uses_left)
        await state.clear()
        await message.answer(
            f"🎟 Промокод <code>{saved_code}</code> сохранён: <b>{days} дн.</b>, остаток активаций: <b>{uses_left}</b>.",
            reply_markup=kb_admin_panel(),
        )
    except Exception:
        await message.answer("Формат: <code>VIP30 30 50</code>", reply_markup=kb_admin_cancel())


@dp.callback_query(F.data == "adm_promo_list")
async def cb_adm_promo_list(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    rows = list_promocodes()
    if not rows:
        text = "<b>📋 Промокодов пока нет.</b>"
    else:
        lines = [f"• <code>{code}</code> — {days} дн. (осталось: {uses})" for code, days, uses in rows]
        text = "<b>📋 Активные промокоды:</b>\n\n" + "\n".join(lines)
    await callback.message.edit_text(text, reply_markup=kb_admin_panel())
    await callback.answer()


@dp.callback_query(F.data == "adm_add_target")
async def cb_adm_add_target(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_add_target)
    await callback.message.edit_text(
        "Отправь запись в формате:\n<code>@username Название_подарка Цена_в_TON</code>\nНапример: <code>@durov PlushPepe-1 8.5</code>",
        reply_markup=kb_admin_cancel(),
    )
    await callback.answer()


@dp.message(AdminStates.waiting_add_target)
async def process_adm_add_target(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        parts = (message.text or "").strip().split()
        uname = parts[0]
        price = float(parts[-1])
        gift_name = " ".join(parts[1:-1]) if len(parts) > 2 else "Gift"
        add_parsed_target(uname, gift_name, price)
        await state.clear()
        await message.answer(
            f"📥 Добавлено: <code>{uname if uname.startswith('@') else '@'+uname}</code> — <b>{gift_name}</b> — <b>{price:g} TON</b>",
            reply_markup=kb_admin_panel(),
        )
    except Exception:
        await message.answer(
            "Формат: <code>@username Название_подарка Цена_в_TON</code>",
            reply_markup=kb_admin_cancel(),
        )


@dp.message(Command("grant"))
async def cmd_grant(message: types.Message, command: CommandObject):
    if not is_admin(message.from_user.id) or not command.args:
        return
    parts = command.args.split()
    target_id = int(parts[0])
    days = int(parts[1]) if len(parts) > 1 else SUB_DAYS
    until_str = grant_sub(target_id, days)
    await message.answer(f"✅ Подписка выдана <code>{target_id}</code> до <b>{until_str}</b>.")


@dp.message(Command("revoke"))
async def cmd_revoke(message: types.Message, command: CommandObject):
    if not is_admin(message.from_user.id) or not command.args:
        return
    target_id = int(command.args.split()[0])
    revoke_sub(target_id)
    await message.answer(f"🚫 Подписка у <code>{target_id}</code> отозвана.")


@dp.message(Command("ban"))
async def cmd_ban(message: types.Message, command: CommandObject):
    if not is_admin(message.from_user.id) or not command.args:
        return
    target_id = int(command.args.split()[0])
    set_user_ban(target_id, True)
    await message.answer(f"🔨 Пользователь <code>{target_id}</code> заблокирован.")


@dp.message(Command("unban"))
async def cmd_unban(message: types.Message, command: CommandObject):
    if not is_admin(message.from_user.id) or not command.args:
        return
    target_id = int(command.args.split()[0])
    set_user_ban(target_id, False)
    await message.answer(f"🔓 Пользователь <code>{target_id}</code> разблокирован.")


# --- ЗАПУСК ---
async def main():
    init_db()
    await bot.delete_webhook(drop_pending_updates=True)
    asyncio.create_task(background_kurigram_parser())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
