"""
Live-трекер лотов NFT-подарков (вместо парсера владельцев).

Что делает:
  * следит за новыми лотами на продажу и присылает их подписчикам в реальном времени;
  * в сообщении: подарок, @продавец, цена, площадка, атрибуты, кнопки «Написать» / «NFT»;
  * у каждого пользователя свои фильтры: цена от/до и коллекции;
  * подписка, промокоды, бан, админ-команды сохранены.

Источники лотов (включаются переменными окружения):
  1) Telegram Market через ваш аккаунт (Telethon): TG_API_ID + TG_API_HASH
  2) Любой JSON-эндпоинт с лотами: LISTINGS_URL (Portals/MRKT и т.п.)

ВАЖНО: источники написаны по документации/памяти и НЕ проверялись на живых данных.
После запуска выполните /debug_source (админ) и посмотрите, что реально приходит.

Установка:  pip install aiogram aiohttp telethon
"""

import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import aiohttp
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

# --- НАСТРОЙКИ ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "9299103380:AAHFSPfy_GN83AyNIZ5Qm2RebYfmovrTMKo")
ADMIN_ID = int(os.getenv("ADMIN_ID", "5981570909"))

WALLET_ADDRESS = "UQD5xHUqraUnBavUz-l5PEySxw3GVj29zgL5eFCjY7LCkRJ6"
ADMIN_USERNAME = "fr7gment"
SUB_DAYS = 90
SUB_PRICE = "2 TON"

# Источник 1: Telegram Market через аккаунт (Telethon)
TG_API_ID = int(os.getenv("TG_API_ID", "0") or 0)
TG_API_HASH = os.getenv("TG_API_HASH", "")
TG_SESSION = os.getenv("TG_SESSION", "tracker_session")

# Источник 2: свой JSON-эндпоинт с лотами
LISTINGS_URL = os.getenv("LISTINGS_URL", "")
LISTINGS_PROXY = os.getenv("LISTINGS_PROXY", "") or None

POLL_DELAY = float(os.getenv("POLL_DELAY", "5"))  # пауза между циклами опроса, сек
MAX_PRICE_DEFAULT = 100000.0

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

DATA_DIR = "/data" if os.path.isdir("/data") else "."
DB_PATH = os.path.join(DATA_DIR, "tracker.db")

SOURCES: list = []


class FilterStates(StatesGroup):
    waiting_min = State()
    waiting_max = State()
    waiting_cols = State()


class PromoStates(StatesGroup):
    waiting_code = State()


# ====================== БАЗА ДАННЫХ ======================
def db(sql: str, params: tuple = (), one=False, many=False):
    conn = sqlite3.connect(DB_PATH, timeout=30)
    try:
        cur = conn.execute(sql, params)
        res = cur.fetchone() if one else cur.fetchall() if many else None
        conn.commit()
        return res
    finally:
        conn.close()


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        f"""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            sub_until TEXT,
            is_banned INTEGER DEFAULT 0,
            live_on INTEGER DEFAULT 0,
            min_ton REAL DEFAULT 0,
            max_ton REAL DEFAULT {MAX_PRICE_DEFAULT},
            collections TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS promocodes (
            code TEXT PRIMARY KEY,
            days INTEGER NOT NULL,
            uses_left INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS promo_activations (
            user_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            PRIMARY KEY (user_id, code)
        );
        CREATE TABLE IF NOT EXISTS seen_listings (
            key TEXT PRIMARY KEY,
            ts INTEGER
        );
        """
    )
    conn.commit()
    conn.close()


def register_user(user_id: int, username: str | None):
    db(
        "INSERT OR IGNORE INTO users (user_id, username) VALUES (?, ?)",
        (user_id, username or "Без юзернейма"),
    )
    if username:
        db("UPDATE users SET username=? WHERE user_id=?", (username, user_id))


def is_banned(user_id: int) -> bool:
    if user_id == ADMIN_ID:
        return False
    row = db("SELECT is_banned FROM users WHERE user_id=?", (user_id,), one=True)
    return bool(row and row[0] == 1)


def set_ban(user_id: int, banned: bool):
    register_user(user_id, None)
    db("UPDATE users SET is_banned=? WHERE user_id=?", (1 if banned else 0, user_id))
    if banned:
        db("UPDATE users SET live_on=0 WHERE user_id=?", (user_id,))


def has_sub(user_id: int) -> tuple[bool, str | None]:
    if user_id == ADMIN_ID:
        return True, "Навсегда (Админ)"
    row = db("SELECT sub_until FROM users WHERE user_id=?", (user_id,), one=True)
    if not row or not row[0]:
        return False, None
    until = datetime.fromisoformat(row[0])
    if until > datetime.now():
        return True, until.strftime("%d.%m.%Y %H:%M")
    return False, None


def extend_sub(user_id: int, days: int) -> str:
    register_user(user_id, None)
    row = db("SELECT sub_until FROM users WHERE user_id=?", (user_id,), one=True)
    now = datetime.now()
    base = now
    if row and row[0]:
        cur_until = datetime.fromisoformat(row[0])
        base = cur_until if cur_until > now else now
    new_until = base + timedelta(days=days)
    db("UPDATE users SET sub_until=? WHERE user_id=?", (new_until.isoformat(), user_id))
    return new_until.strftime("%d.%m.%Y %H:%M")


def revoke_sub(user_id: int):
    db("UPDATE users SET sub_until=NULL, live_on=0 WHERE user_id=?", (user_id,))


def create_promo(code: str, days: int, uses: int = 100) -> str:
    code = code.strip().upper()
    db(
        "INSERT INTO promocodes (code, days, uses_left) VALUES (?,?,?) "
        "ON CONFLICT(code) DO UPDATE SET days=excluded.days, uses_left=excluded.uses_left",
        (code, days, uses),
    )
    return code


def apply_promo(user_id: int, code: str) -> tuple[bool, str]:
    code = code.strip().upper()
    promo = db("SELECT days, uses_left FROM promocodes WHERE code=?", (code,), one=True)
    if not promo:
        return False, "❌ Промокод не найден."
    days, uses_left = promo
    if uses_left <= 0:
        return False, "❌ Лимит активаций этого промокода исчерпан."
    if db(
        "SELECT 1 FROM promo_activations WHERE user_id=? AND code=?",
        (user_id, code),
        one=True,
    ):
        return False, "❌ Вы уже активировали этот промокод."
    until = extend_sub(user_id, days)
    db("UPDATE promocodes SET uses_left=uses_left-1 WHERE code=?", (code,))
    db("INSERT INTO promo_activations (user_id, code) VALUES (?,?)", (user_id, code))
    return True, f"✅ Промокод <code>{code}</code> активирован! Подписка до <b>{until}</b>."


def get_prefs(user_id: int) -> dict:
    row = db(
        "SELECT live_on, min_ton, max_ton, collections FROM users WHERE user_id=?",
        (user_id,),
        one=True,
    )
    if not row:
        return {"live": 0, "min": 0.0, "max": MAX_PRICE_DEFAULT, "cols": ""}
    return {"live": row[0], "min": row[1], "max": row[2], "cols": row[3] or ""}


def mark_new(keys: list[str]) -> set[str]:
    """Записывает ключи лотов и возвращает те, которых раньше не было."""
    new: set[str] = set()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    try:
        now = int(time.time())
        for k in keys:
            cur = conn.execute(
                "INSERT OR IGNORE INTO seen_listings (key, ts) VALUES (?,?)", (k, now)
            )
            if cur.rowcount:
                new.add(k)
        # чистим старое (старше 14 дней)
        conn.execute("DELETE FROM seen_listings WHERE ts < ?", (now - 14 * 86400,))
        conn.commit()
    finally:
        conn.close()
    return new


# ====================== ЛОТЫ И ИСТОЧНИКИ ======================
@dataclass
class Listing:
    key: str
    title: str
    number: str = ""
    seller: str = ""
    price_ton: float | None = None
    price_stars: int | None = None
    market: str = ""
    attrs: list[str] = field(default_factory=list)
    nft_url: str = ""


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def matches(l: Listing, prefs: dict) -> bool:
    cols = [_norm(c) for c in prefs["cols"].split(",") if _norm(c)]
    if cols:
        t = _norm(l.title)
        if not any(c in t or t in c for c in cols):
            return False
    no_price_filter = prefs["min"] <= 0 and prefs["max"] >= MAX_PRICE_DEFAULT
    if l.price_ton is not None:
        return prefs["min"] <= l.price_ton <= prefs["max"]
    return no_price_filter  # лоты в звёздах/без цены только если фильтр по цене не задан


class TelegramResaleSource:
    """Лоты официального Telegram Market (перепродажа подарков) через MTProto."""

    name = "Telegram Market"

    def __init__(self, client):
        self.client = client
        self.gift_ids: list[int] = []
        self.refreshed = 0.0

    async def refresh(self):
        from telethon.tl import functions

        res = await self.client(functions.payments.GetStarGiftsRequest(hash=0))
        gifts = getattr(res, "gifts", []) or []
        self.gift_ids = [
            g.id for g in gifts if getattr(g, "availability_resale", 0)
        ] or [g.id for g in gifts]
        self.refreshed = time.time()
        logging.info(f"[TG] коллекций для опроса: {len(self.gift_ids)}")

    def parse(self, res) -> list[Listing]:
        users = {u.id: u for u in getattr(res, "users", []) or []}
        out: list[Listing] = []
        for g in getattr(res, "gifts", []) or []:
            owner = getattr(g, "owner_id", None)
            u = users.get(getattr(owner, "user_id", None))
            username = ""
            if u:
                username = getattr(u, "username", None) or next(
                    (
                        x.username
                        for x in (getattr(u, "usernames", None) or [])
                        if getattr(x, "active", True)
                    ),
                    "",
                ) or ""
            ton = stars = None
            for a in getattr(g, "resell_amount", None) or []:
                amt = getattr(a, "amount", 0)
                if "Ton" in type(a).__name__:
                    ton = round(amt / 1e9, 2)
                else:
                    stars = int(amt)
            if stars is None and getattr(g, "resell_stars", None):
                stars = int(g.resell_stars)
            slug = getattr(g, "slug", "") or ""
            attrs = [
                a.name for a in (getattr(g, "attributes", None) or [])
                if getattr(a, "name", None)
            ]
            out.append(
                Listing(
                    key=f"tg:{slug or g.id}:{ton or stars}",
                    title=getattr(g, "title", "") or "Gift",
                    number=str(getattr(g, "num", "") or ""),
                    seller=username,
                    price_ton=ton,
                    price_stars=stars,
                    market=self.name,
                    attrs=attrs,
                    nft_url=f"https://t.me/nft/{slug}" if slug else "",
                )
            )
        return out

    async def fetch(self) -> list[Listing]:
        from telethon.errors import FloodWaitError
        from telethon.tl import functions

        if not self.gift_ids or time.time() - self.refreshed > 1800:
            await self.refresh()
        sem = asyncio.Semaphore(4)

        async def one(gid: int) -> list[Listing]:
            async with sem:
                try:
                    res = await self.client(
                        functions.payments.GetResaleStarGiftsRequest(
                            gift_id=gid, offset="", limit=30
                        )
                    )
                except FloodWaitError as e:
                    logging.warning(f"[TG] FloodWait {e.seconds} сек")
                    await asyncio.sleep(e.seconds)
                    return []
                except Exception as e:
                    logging.warning(f"[TG] gift {gid}: {e}")
                    return []
                await asyncio.sleep(0.2)
                return self.parse(res)

        chunks = await asyncio.gather(*(one(g) for g in self.gift_ids))
        return [l for c in chunks for l in c]

    async def debug(self) -> str:
        from telethon.tl import functions

        if not self.gift_ids:
            await self.refresh()
        if not self.gift_ids:
            return "TG: список подарков пуст."
        res = await self.client(
            functions.payments.GetResaleStarGiftsRequest(
                gift_id=self.gift_ids[0], offset="", limit=2
            )
        )
        gifts = getattr(res, "gifts", []) or []
        parsed = self.parse(res)
        raw = repr(gifts[0])[:1200] if gifts else "пусто"
        return (
            f"TG: коллекций {len(self.gift_ids)}, лотов на странице {len(gifts)}, "
            f"распознано {len(parsed)}\nПример: {raw}"
        )


class HttpSource:
    """Любой JSON-эндпоинт с лотами. Поля подбираются по типичным названиям."""

    name = "HTTP"

    @staticmethod
    def _items(data) -> list:
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for k in ("results", "items", "data", "listings", "gifts", "nfts"):
                v = data.get(k)
                if isinstance(v, list):
                    return v
                if isinstance(v, dict):
                    for k2 in ("results", "items", "listings"):
                        if isinstance(v.get(k2), list):
                            return v[k2]
        return []

    @staticmethod
    def _price(item: dict):
        for k, v in item.items():
            if "price" in str(k).lower() and isinstance(v, (int, float)) and v > 0:
                return float(v)
        return None

    def parse(self, data) -> list[Listing]:
        out = []
        for it in self._items(data):
            if not isinstance(it, dict):
                continue
            owner = it.get("owner") or it.get("seller")
            seller = (
                it.get("seller_username") or it.get("sellerUsername")
                or it.get("ownerUsername") or it.get("username")
                or (owner.get("username") if isinstance(owner, dict) else owner)
                or ""
            )
            seller = str(seller).replace("t.me/", "").lstrip("@")
            title = str(it.get("name") or it.get("title") or it.get("giftName") or "Gift")
            num = str(it.get("number") or it.get("giftNumber") or it.get("num") or "")
            slug = str(it.get("slug") or "") or (
                re.sub(r"[^A-Za-z0-9]", "", title) + (f"-{num}" if num else "")
            )
            price = self._price(it)
            out.append(
                Listing(
                    key=f"http:{it.get('id') or slug}:{price}",
                    title=title,
                    number=num,
                    seller=seller,
                    price_ton=round(price, 2) if price else None,
                    market=str(it.get("market") or it.get("marketplace") or "market"),
                    attrs=[],
                    nft_url=f"https://t.me/nft/{slug}" if slug else "",
                )
            )
        return out

    async def _get(self):
        async with aiohttp.ClientSession() as s:
            async with s.get(
                LISTINGS_URL,
                proxy=LISTINGS_PROXY,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as r:
                return r.status, (await r.json(content_type=None) if r.status == 200 else None)

    async def fetch(self) -> list[Listing]:
        status, data = await self._get()
        if status != 200:
            logging.warning(f"[HTTP] статус {status}")
            return []
        return self.parse(data)

    async def debug(self) -> str:
        status, data = await self._get()
        if status != 200:
            return f"HTTP: статус {status}"
        items = self._items(data)
        sample = json.dumps(items[0], ensure_ascii=False)[:1200] if items else "пусто"
        return f"HTTP: статус 200, записей {len(items)}, распознано {len(self.parse(data))}\nПример: {sample}"


# ====================== РАССЫЛКА ЛОТОВ ======================
def format_listing(l: Listing) -> str:
    name = f"{l.title} #{l.number}" if l.number else l.title
    if l.nft_url:
        head = f'🎁 <a href="{l.nft_url}">{html.escape(name)}</a>'
    else:
        head = f"🎁 {html.escape(name)}"
    seller = f"@{html.escape(l.seller)}" if l.seller else "скрыт"
    if l.price_ton is not None:
        price = f"{l.price_ton:g} TON"
    elif l.price_stars is not None:
        price = f"{l.price_stars:,} ⭐"
    else:
        price = "цена не указана"
    lines = [head, f"👤 {seller}", f"💰 <b>{price}</b> · {html.escape(l.market)}"]
    if l.attrs:
        lines.append("🧬 " + " | ".join(html.escape(a) for a in l.attrs))
    return "\n".join(lines)


def kb_listing(l: Listing) -> InlineKeyboardMarkup | None:
    row = []
    if l.seller:
        row.append(InlineKeyboardButton(text="✉️ Написать", url=f"https://t.me/{l.seller}"))
    if l.nft_url:
        row.append(InlineKeyboardButton(text="🎁 NFT", url=l.nft_url))
    return InlineKeyboardMarkup(inline_keyboard=[row]) if row else None


async def send_listing(user_id: int, l: Listing):
    try:
        await bot.send_message(
            user_id,
            format_listing(l),
            reply_markup=kb_listing(l),
            disable_web_page_preview=False,
        )
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after)
        await send_listing(user_id, l)
    except TelegramForbiddenError:
        db("UPDATE users SET live_on=0 WHERE user_id=?", (user_id,))
    except TelegramBadRequest as e:
        logging.warning(f"[SEND] {user_id}: {e}")


async def broadcast(listings: list[Listing]):
    users = db("SELECT user_id FROM users WHERE live_on=1 AND is_banned=0", many=True)
    for (uid,) in users:
        if not has_sub(uid)[0]:
            db("UPDATE users SET live_on=0 WHERE user_id=?", (uid,))
            continue
        prefs = get_prefs(uid)
        for l in listings:
            if matches(l, prefs):
                await send_listing(uid, l)
                await asyncio.sleep(0.05)


async def poller():
    logging.info("[POLL] Трекер запущен.")
    warm = False
    while True:
        try:
            all_listings: list[Listing] = []
            for src in SOURCES:
                try:
                    all_listings += await src.fetch()
                except Exception as e:
                    logging.warning(f"[POLL] источник {src.name}: {e}")
            by_key = {l.key: l for l in all_listings}
            new_keys = await asyncio.to_thread(mark_new, list(by_key))
            if warm and new_keys:
                logging.info(f"[POLL] новых лотов: {len(new_keys)}")
                await broadcast([by_key[k] for k in new_keys])
            elif not warm:
                warm = True  # первый проход только запоминаем, чтобы не засыпать лотами
                logging.info(f"[POLL] прогрев: запомнено {len(by_key)} лотов")
        except Exception as e:
            logging.warning(f"[POLL] ошибка цикла: {e}")
        await asyncio.sleep(POLL_DELAY)


# ====================== КЛАВИАТУРЫ И ТЕКСТЫ ======================
def kb_welcome() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💳 Купить подписку ({SUB_PRICE})", callback_data="pay_menu")],
        [InlineKeyboardButton(text="🎟 Ввести промокод", callback_data="enter_promo")],
    ])


def kb_pay() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Я оплатил", callback_data="paid_confirm")],
        [InlineKeyboardButton(text="🔙 Назад", callback_data="back_start")],
    ])


def kb_write_admin() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"✉️ Написать @{ADMIN_USERNAME}", url=f"https://t.me/{ADMIN_USERNAME}")],
        [InlineKeyboardButton(text="🔙 Вернуться к реквизитам", callback_data="pay_menu")],
    ])


def kb_main(user_id: int) -> InlineKeyboardMarkup:
    live = get_prefs(user_id)["live"]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="🔴 Live: ВКЛ (выключить)" if live else "🟢 Включить Live",
            callback_data="live_toggle",
        )],
        [InlineKeyboardButton(text="⚙️ Фильтры", callback_data="menu_filters")],
        [
            InlineKeyboardButton(text="👤 Профиль", callback_data="menu_profile"),
            InlineKeyboardButton(text="🎟 Промокод", callback_data="enter_promo"),
        ],
    ])


def kb_filters() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="💰 Цена от", callback_data="fl_min"),
            InlineKeyboardButton(text="💰 Цена до", callback_data="fl_max"),
        ],
        [InlineKeyboardButton(text="🎁 Коллекции", callback_data="fl_cols")],
        [InlineKeyboardButton(text="♻️ Сбросить фильтры", callback_data="fl_reset")],
        [InlineKeyboardButton(text="← В меню", callback_data="back_start")],
    ])


TEXT_BANNED = "<b>🚫 Ваш доступ к боту заблокирован.</b>"
TEXT_NO_SUB = (
    "<b>🔒 Для доступа нужна подписка!</b>\n\n"
    f"• Срок: <b>{SUB_DAYS} дней</b>\n• Цена: <b>{SUB_PRICE}</b>"
)
TEXT_START_UNPAID = (
    "<b>⚡ Live-трекер NFT-подарков</b>\n\n"
    "Новые лоты на продажу прилетают сюда сразу после выставления: подарок, "
    "продавец, цена и кнопка «Написать».\n\n"
    f"🔒 Доступ по подписке: <b>{SUB_DAYS} дней — {SUB_PRICE}</b>.\n"
    "Купите подписку или активируйте промокод 👇"
)
TEXT_PAY = (
    f"<b>💎 Подписка на 3 месяца ({SUB_PRICE})</b>\n\n"
    f"Переведите ровно <b>{SUB_PRICE}</b> в сети <b>TON</b> на адрес:\n\n"
    f"<code>{WALLET_ADDRESS}</code>\n"
    "<i>(нажмите на адрес, чтобы скопировать)</i>\n\n"
    "1. Сделайте скриншот транзакции или скопируйте хэш.\n"
    "2. Нажмите «✅ Я оплатил».\n"
    f"3. Отправьте чек <b>@{ADMIN_USERNAME}</b> для активации."
)
TEXT_PAID = (
    "<b>⏳ Заявка создана!</b>\n\n"
    f"Отправьте скриншот перевода: 👉 <b>@{ADMIN_USERNAME}</b>\n\n"
    "<i>После проверки бот пришлёт уведомление об открытии доступа.</i>"
)


def main_text(user_id: int) -> str:
    live = get_prefs(user_id)["live"]
    status = "🔴 включён — новые лоты приходят сюда" if live else "⚪ выключен"
    return f"<b>⚡ Live-трекер NFT-подарков</b>\n\n✅ Подписка активна.\nLive: {status}"


def filters_text(user_id: int) -> str:
    p = get_prefs(user_id)
    mx = "без лимита" if p["max"] >= MAX_PRICE_DEFAULT else f"{p['max']:g} TON"
    cols = p["cols"] or "все"
    return (
        "<b>⚙️ Фильтры Live</b>\n\n"
        f"• Цена от: <b>{p['min']:g} TON</b>\n"
        f"• Цена до: <b>{mx}</b>\n"
        f"• Коллекции: <b>{html.escape(cols)}</b>"
    )


async def guard_msg(m: types.Message) -> bool:
    if is_banned(m.from_user.id):
        await m.answer(TEXT_BANNED)
        return True
    return False


async def guard_cb(c: types.CallbackQuery) -> bool:
    if is_banned(c.from_user.id):
        await c.answer("Вы заблокированы", show_alert=True)
        return True
    return False


async def need_sub(c: types.CallbackQuery) -> bool:
    if not has_sub(c.from_user.id)[0]:
        await c.answer("Нужна подписка", show_alert=True)
        await c.message.answer(TEXT_NO_SUB, reply_markup=kb_welcome())
        return True
    return False


# ====================== ХЭНДЛЕРЫ ПОЛЬЗОВАТЕЛЕЙ ======================
@dp.message(Command("start"))
async def cmd_start(m: types.Message, state: FSMContext):
    await state.clear()
    register_user(m.from_user.id, m.from_user.username)
    if await guard_msg(m):
        return
    if has_sub(m.from_user.id)[0]:
        await m.answer(main_text(m.from_user.id), reply_markup=kb_main(m.from_user.id))
    else:
        await m.answer(TEXT_START_UNPAID, reply_markup=kb_welcome())


@dp.callback_query(F.data == "back_start")
async def cb_back(c: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if await guard_cb(c):
        return
    if has_sub(c.from_user.id)[0]:
        await c.message.edit_text(main_text(c.from_user.id), reply_markup=kb_main(c.from_user.id))
    else:
        await c.message.edit_text(TEXT_START_UNPAID, reply_markup=kb_welcome())
    await c.answer()


@dp.callback_query(F.data == "pay_menu")
async def cb_pay(c: types.CallbackQuery):
    if await guard_cb(c):
        return
    await c.message.edit_text(TEXT_PAY, reply_markup=kb_pay())
    await c.answer()


@dp.callback_query(F.data == "paid_confirm")
async def cb_paid(c: types.CallbackQuery):
    if await guard_cb(c):
        return
    await c.message.edit_text(TEXT_PAID, reply_markup=kb_write_admin())
    await c.answer()


@dp.message(Command("promo"))
async def cmd_promo(m: types.Message, command: CommandObject, state: FSMContext):
    register_user(m.from_user.id, m.from_user.username)
    if await guard_msg(m):
        return
    if not command.args:
        await state.set_state(PromoStates.waiting_code)
        await m.answer("🎟 Введите промокод одним сообщением:")
        return
    ok, text = apply_promo(m.from_user.id, command.args)
    await m.answer(text, reply_markup=kb_main(m.from_user.id) if ok else kb_welcome())


@dp.callback_query(F.data == "enter_promo")
async def cb_enter_promo(c: types.CallbackQuery, state: FSMContext):
    if await guard_cb(c):
        return
    await state.set_state(PromoStates.waiting_code)
    await c.message.answer("🎟 Введите промокод одним сообщением:")
    await c.answer()


@dp.message(PromoStates.waiting_code)
async def process_promo(m: types.Message, state: FSMContext):
    await state.clear()
    if await guard_msg(m):
        return
    ok, text = apply_promo(m.from_user.id, m.text or "")
    await m.answer(text, reply_markup=kb_main(m.from_user.id) if ok else kb_welcome())


@dp.callback_query(F.data == "menu_profile")
async def cb_profile(c: types.CallbackQuery):
    if await guard_cb(c) or await need_sub(c):
        return
    _, until = has_sub(c.from_user.id)
    await c.message.edit_text(
        f"<b>👤 Профиль</b>\n\nID: <code>{c.from_user.id}</code>\n"
        f"Подписка активна до: <b>{until}</b>",
        reply_markup=kb_main(c.from_user.id),
    )
    await c.answer()


@dp.callback_query(F.data == "live_toggle")
async def cb_live(c: types.CallbackQuery):
    if await guard_cb(c) or await need_sub(c):
        return
    new = 0 if get_prefs(c.from_user.id)["live"] else 1
    db("UPDATE users SET live_on=? WHERE user_id=?", (new, c.from_user.id))
    await c.message.edit_text(main_text(c.from_user.id), reply_markup=kb_main(c.from_user.id))
    await c.answer("Live включён" if new else "Live выключен")


@dp.callback_query(F.data == "menu_filters")
async def cb_filters(c: types.CallbackQuery):
    if await guard_cb(c) or await need_sub(c):
        return
    await c.message.edit_text(filters_text(c.from_user.id), reply_markup=kb_filters())
    await c.answer()


@dp.callback_query(F.data == "fl_reset")
async def cb_fl_reset(c: types.CallbackQuery):
    if await guard_cb(c) or await need_sub(c):
        return
    db(
        "UPDATE users SET min_ton=0, max_ton=?, collections='' WHERE user_id=?",
        (MAX_PRICE_DEFAULT, c.from_user.id),
    )
    await c.message.edit_text(filters_text(c.from_user.id), reply_markup=kb_filters())
    await c.answer("Фильтры сброшены")


@dp.callback_query(F.data.in_({"fl_min", "fl_max", "fl_cols"}))
async def cb_fl_ask(c: types.CallbackQuery, state: FSMContext):
    if await guard_cb(c) or await need_sub(c):
        return
    if c.data == "fl_min":
        await state.set_state(FilterStates.waiting_min)
        await c.message.answer("Минимальная цена в TON (например <code>5</code>, 0 — без минимума):")
    elif c.data == "fl_max":
        await state.set_state(FilterStates.waiting_max)
        await c.message.answer("Максимальная цена в TON (например <code>50</code>, 0 — без лимита):")
    else:
        await state.set_state(FilterStates.waiting_cols)
        await c.message.answer(
            "Коллекции через запятую, например <code>PlushPepe, DurovsCap</code>.\n"
            "Отправьте <code>все</code>, чтобы получать любые."
        )
    await c.answer()


def _num(text: str) -> float | None:
    try:
        v = float((text or "").replace(",", ".").strip())
        return v if v >= 0 else None
    except ValueError:
        return None


@dp.message(FilterStates.waiting_min)
async def fl_set_min(m: types.Message, state: FSMContext):
    v = _num(m.text)
    if v is None:
        await m.answer("Нужно число, например <code>5</code>.")
        return
    db("UPDATE users SET min_ton=? WHERE user_id=?", (v, m.from_user.id))
    await state.clear()
    await m.answer(filters_text(m.from_user.id), reply_markup=kb_filters())


@dp.message(FilterStates.waiting_max)
async def fl_set_max(m: types.Message, state: FSMContext):
    v = _num(m.text)
    if v is None:
        await m.answer("Нужно число, например <code>50</code>.")
        return
    db(
        "UPDATE users SET max_ton=? WHERE user_id=?",
        (v if v > 0 else MAX_PRICE_DEFAULT, m.from_user.id),
    )
    await state.clear()
    await m.answer(filters_text(m.from_user.id), reply_markup=kb_filters())


@dp.message(FilterStates.waiting_cols)
async def fl_set_cols(m: types.Message, state: FSMContext):
    text = (m.text or "").strip()
    cols = "" if text.lower() in {"все", "всё", "all", "0"} else text
    db("UPDATE users SET collections=? WHERE user_id=?", (cols, m.from_user.id))
    await state.clear()
    await m.answer(filters_text(m.from_user.id), reply_markup=kb_filters())


# ====================== АДМИН-КОМАНДЫ ======================
def is_admin(uid: int) -> bool:
    return uid == ADMIN_ID


@dp.message(Command("admin"))
async def cmd_admin(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    await m.answer(
        "<b>🛡 Админ-команды</b>\n\n"
        "<code>/grant ID [дни]</code> — выдать подписку\n"
        "<code>/revoke ID</code> — забрать подписку\n"
        "<code>/ban ID</code> · <code>/unban ID</code>\n"
        "<code>/newpromo КОД ДНИ [лимит]</code> — создать промокод\n"
        "<code>/promos</code> — список промокодов\n"
        "<code>/stats</code> — статистика\n"
        "<code>/debug_source</code> — проверка источников лотов"
    )


@dp.message(Command("grant"))
async def cmd_grant(m: types.Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not command.args:
        return
    parts = command.args.split()
    try:
        uid = int(parts[0])
        days = int(parts[1]) if len(parts) > 1 else SUB_DAYS
    except ValueError:
        await m.answer("Формат: <code>/grant 123456789 30</code>")
        return
    await m.answer(f"✅ Подписка выдана <code>{uid}</code> до <b>{extend_sub(uid, days)}</b>.")


@dp.message(Command("revoke"))
async def cmd_revoke(m: types.Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not command.args:
        return
    try:
        uid = int(command.args.split()[0])
    except ValueError:
        return
    revoke_sub(uid)
    await m.answer(f"🚫 Подписка у <code>{uid}</code> отозвана.")


@dp.message(Command("ban"))
async def cmd_ban(m: types.Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not command.args:
        return
    try:
        uid = int(command.args.split()[0])
    except ValueError:
        return
    set_ban(uid, True)
    await m.answer(f"🔨 <code>{uid}</code> заблокирован.")


@dp.message(Command("unban"))
async def cmd_unban(m: types.Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not command.args:
        return
    try:
        uid = int(command.args.split()[0])
    except ValueError:
        return
    set_ban(uid, False)
    await m.answer(f"🔓 <code>{uid}</code> разблокирован.")


@dp.message(Command("newpromo"))
async def cmd_newpromo(m: types.Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not command.args:
        return
    parts = command.args.split()
    try:
        code = create_promo(parts[0], int(parts[1]), int(parts[2]) if len(parts) > 2 else 100)
    except (ValueError, IndexError):
        await m.answer("Формат: <code>/newpromo VIP30 30 50</code>")
        return
    await m.answer(f"🎟 Промокод <code>{code}</code> сохранён.")


@dp.message(Command("promos"))
async def cmd_promos(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    rows = db("SELECT code, days, uses_left FROM promocodes ORDER BY code", many=True)
    if not rows:
        await m.answer("Промокодов нет.")
        return
    await m.answer(
        "<b>📋 Промокоды:</b>\n\n"
        + "\n".join(f"• <code>{c}</code> — {d} дн. (осталось {u})" for c, d, u in rows)
    )


@dp.message(Command("stats"))
async def cmd_stats(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    total = db("SELECT COUNT(*) FROM users", one=True)[0]
    live = db("SELECT COUNT(*) FROM users WHERE live_on=1", one=True)[0]
    seen = db("SELECT COUNT(*) FROM seen_listings", one=True)[0]
    await m.answer(
        f"<b>📊 Статистика</b>\n\nПользователей: <b>{total}</b>\n"
        f"С включённым Live: <b>{live}</b>\nЗапомнено лотов: <b>{seen}</b>\n"
        f"Источников подключено: <b>{len(SOURCES)}</b>"
    )


@dp.message(Command("debug_source"))
async def cmd_debug_source(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    if not SOURCES:
        await m.answer(
            "❌ Нет источников. Задайте TG_API_ID и TG_API_HASH (Telegram Market) "
            "или LISTINGS_URL (свой JSON-эндпоинт) и перезапустите бота."
        )
        return
    for src in SOURCES:
        try:
            text = await src.debug()
        except Exception as e:
            text = f"{src.name}: ошибка — {e}"
        await m.answer(f"<code>{html.escape(text[:3500])}</code>")


# ====================== ЗАПУСК ======================
async def main():
    init_db()
    await bot.delete_webhook(drop_pending_updates=True)

    if TG_API_ID and TG_API_HASH:
        from telethon import TelegramClient

        client = TelegramClient(TG_SESSION, TG_API_ID, TG_API_HASH)
        await client.start()  # при первом запуске спросит номер и код в терминале
        SOURCES.append(TelegramResaleSource(client))
    if LISTINGS_URL:
        SOURCES.append(HttpSource())
    if not SOURCES:
        logging.warning(
            "Источники лотов не заданы (TG_API_ID/TG_API_HASH или LISTINGS_URL). "
            "Бот запустится, но лоты приходить не будут."
        )

    asyncio.create_task(poller())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
