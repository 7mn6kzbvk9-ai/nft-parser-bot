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
from urllib.parse import quote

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
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

# --- НАСТРОЙКИ ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "9299103380:AAHFSPfy_GN83AyNIZ5Qm2RebYfmovrTMKo")
ADMIN_ID = int(os.getenv("ADMIN_ID", "5981570909"))

WALLET_ADDRESS = "UQD5xHUqraUnBavUz-l5PEySxw3GVj29zgL5eFCjY7LCkRJ6"
ADMIN_USERNAME = "fr7gment"
SUB_DAYS = 90
SUB_PRICE = "2 TON"

# Источник 1: Telegram Market (MTProto / Telethon)
TG_API_ID = int(os.getenv("TG_API_ID", "34179851") or 0)
TG_API_HASH = os.getenv("TG_API_HASH", "51327bc162bfa3b527719d62654f284f").strip()
TG_SESSION = os.getenv("TG_SESSION", "tracker_session").strip()

# Источник 2: дополнительный JSON-эндпоинт с лотами (необязательно)
LISTINGS_URL = os.getenv("LISTINGS_URL", "").strip()
LISTINGS_PROXY = os.getenv("LISTINGS_PROXY", "").strip() or None

POLL_DELAY = float(os.getenv("POLL_DELAY", "6"))
SEND_DELAY = float(os.getenv("SEND_DELAY", "2.5"))
SEARCH_NOW_LIMIT = 10
MAX_PRICE_DEFAULT = 100000.0
COLS_PER_PAGE = 14

WRITE_TEMPLATE_TEXT = (
    "Здравствуйте, продаёте нфт? Предложу хорошую сумму и не заставлю кидать первым"
)

TON_PRESETS: dict[str, tuple[float, float, str]] = {
    "5_10": (5.0, 10.0, "5–10 TON"),
    "10_30": (10.0, 30.0, "10–30 TON"),
    "30_500": (30.0, 500.0, "30–500 TON"),
}

ALL_COLLECTIONS = [
    "Plush Pepe",
    "Durov's Cap",
    "Precious Peach",
    "Astral Shard",
    "Eternal Rose",
    "Signet Ring",
    "Vintage Cigar",
    "Toy Bear",
    "Cookie Heart",
    "Lol Pop",
    "Diamond Ring",
    "Loot Bag",
    "Santa Hat",
    "Spiced Wine",
    "Jelly Bunny",
    "Perfume Bottle",
    "Berry Box",
    "Magic Potion",
    "Kissed Frog",
    "Hex Pot",
    "Evil Eye",
    "Sharp Tongue",
    "Trapped Heart",
    "Skull Flower",
    "Scared Cat",
    "Spy Agaric",
    "Homemade Cake",
    "Genie Lamp",
    "Lunar Snake",
    "Party Sparkler",
    "Jester Hat",
    "Witch Hat",
    "Hanging Star",
    "Love Candle",
    "Desk Calendar",
    "Jingle Bells",
    "Snow Mittens",
    "Voodoo Doll",
    "Mad Pumpkin",
    "Hypno Lollipop",
    "B-Day Candle",
    "Bunny Muffin",
    "Flying Broom",
    "Crystal Ball",
    "Eternal Candle",
    "Swiss Watch",
    "Ginger Cookie",
    "Mini Oscar",
    "Ion Gem",
    "Star Notepad",
    "Love Potion",
    "Sakura Flower",
    "Sleigh Bell",
    "Top Hat",
    "Record Player",
    "Winter Wreath",
    "Snow Globe",
    "Electric Skull",
    "Tama Gadget",
    "Candy Cane",
    "Neko Helmet",
    "Jack-in-the-Box",
    "Easter Egg",
    "Bonded Ring",
    "Pet Snake",
    "Snake Box",
    "Xmas Stocking",
    "Big Year",
    "Holiday Drink",
    "Gem Signet",
    "Light Sword",
    "Restless Jar",
    "Nail Bracelet",
    "Heart Locket",
    "Lush Bouquet",
    "Bow Tie",
    "Heroic Helmet",
]

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

DATA_DIR = "/data" if os.path.isdir("/data") else "."
DB_PATH = os.path.join(DATA_DIR, "tracker.db")

SOURCES: list = []
KNOWN_COLLECTIONS: list[str] = list(ALL_COLLECTIONS)
TG_CLIENT = None
PREV_ACTIVE_LISTINGS: dict[str, "Listing"] = {}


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
        CREATE TABLE IF NOT EXISTS cancelled_listings (
            key TEXT PRIMARY KEY,
            title TEXT,
            seller TEXT,
            price_ton REAL,
            nft_url TEXT,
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


def set_price_range(user_id: int, min_ton: float, max_ton: float):
    register_user(user_id, None)
    db(
        "UPDATE users SET min_ton=?, max_ton=? WHERE user_id=?",
        (float(min_ton), float(max_ton), user_id),
    )


def set_live_state(user_id: int, enabled: bool):
    register_user(user_id, None)
    db(
        "UPDATE users SET live_on=? WHERE user_id=?",
        (1 if enabled else 0, user_id),
    )


def get_selected_cols(user_id: int) -> list[str]:
    raw = get_prefs(user_id)["cols"]
    return [c.strip() for c in raw.split(",") if c.strip()]


def set_selected_cols(user_id: int, cols: list[str]):
    seen = set()
    clean = []
    for c in cols:
        key = _norm(c)
        if key and key not in seen:
            seen.add(key)
            clean.append(c.strip())
    db("UPDATE users SET collections=? WHERE user_id=?", (", ".join(clean), user_id))


def mark_new(keys: list[str]) -> set[str]:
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
        conn.execute("DELETE FROM seen_listings WHERE ts < ?", (now - 14 * 86400,))
        conn.commit()
    finally:
        conn.close()
    return new


def record_cancelled(listings: list["Listing"]):
    if not listings:
        return
    conn = sqlite3.connect(DB_PATH, timeout=30)
    try:
        now = int(time.time())
        for l in listings:
            conn.execute(
                "INSERT OR REPLACE INTO cancelled_listings "
                "(key, title, seller, price_ton, nft_url, ts) VALUES (?,?,?,?,?,?)",
                (f"cancel:{l.key}", l.title, l.seller, l.price_ton, l.nft_url, now),
            )
        conn.execute("DELETE FROM cancelled_listings WHERE ts < ?", (now - 7 * 86400,))
        conn.commit()
    finally:
        conn.close()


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
    is_cancelled: bool = False


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _build_nft_url(slug: str, title: str, number: str) -> str:
    if slug:
        return f"https://t.me/nft/{slug}"
    clean_title = re.sub(r"[^A-Za-z0-9]", "", title or "")
    if clean_title and number:
        return f"https://t.me/nft/{clean_title}-{number}"
    return ""


def _register_collection_name(title: str):
    clean = (title or "").strip()
    if not clean:
        return
    norm_new = _norm(clean)
    if not norm_new:
        return
    if not any(_norm(x) == norm_new for x in KNOWN_COLLECTIONS):
        KNOWN_COLLECTIONS.append(clean)


def matches(l: Listing, prefs: dict) -> bool:
    cols = [_norm(c) for c in prefs["cols"].split(",") if _norm(c)]
    if cols:
        t = _norm(l.title)
        if not any(c in t or t in c for c in cols):
            return False
    no_price_filter = prefs["min"] <= 0 and prefs["max"] >= MAX_PRICE_DEFAULT
    if l.price_ton is not None:
        return prefs["min"] <= l.price_ton <= prefs["max"]
    return no_price_filter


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
        for g in gifts:
            title = getattr(g, "title", "") or ""
            if title:
                _register_collection_name(title)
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
                username = (
                    getattr(u, "username", None)
                    or next(
                        (
                            x.username
                            for x in (getattr(u, "usernames", None) or [])
                            if getattr(x, "active", True)
                        ),
                        "",
                    )
                    or ""
                )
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
            title = getattr(g, "title", "") or "Gift"
            num = str(getattr(g, "num", "") or "")
            _register_collection_name(title)
            attrs = [
                a.name
                for a in (getattr(g, "attributes", None) or [])
                if getattr(a, "name", None)
            ]
            out.append(
                Listing(
                    key=f"tg:{slug or g.id}:{num}:{ton or stars}",
                    title=title,
                    number=num,
                    seller=username,
                    price_ton=ton,
                    price_stars=stars,
                    market=self.name,
                    attrs=attrs,
                    nft_url=_build_nft_url(slug, title, num),
                )
            )
        return out

    async def fetch(self) -> list[Listing]:
        from telethon.errors import FloodWaitError
        from telethon.tl import functions

        if not self.gift_ids or time.time() - self.refreshed > 1800:
            await self.refresh()
        sem = asyncio.Semaphore(2)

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
                    await asyncio.sleep(min(e.seconds, 15))
                    return []
                except Exception as e:
                    logging.warning(f"[TG] gift {gid}: {e}")
                    return []
                await asyncio.sleep(0.45)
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
        raw = repr(gifts[0])[:1000] if gifts else "пусто"
        return (
            f"TG: коллекций {len(self.gift_ids)}, лотов на странице {len(gifts)}, "
            f"распознано {len(parsed)}\nПример: {html.escape(raw)}"
        )


class HttpSource:
    """Любой JSON-эндпоинт с лотами."""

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
                it.get("seller_username")
                or it.get("sellerUsername")
                or it.get("ownerUsername")
                or it.get("username")
                or (owner.get("username") if isinstance(owner, dict) else owner)
                or ""
            )
            seller = str(seller).replace("t.me/", "").lstrip("@")
            title = str(
                it.get("name") or it.get("title") or it.get("giftName") or "Gift"
            )
            _register_collection_name(title)
            num = str(it.get("number") or it.get("giftNumber") or it.get("num") or "")
            slug = str(it.get("slug") or "")
            price = self._price(it)
            out.append(
                Listing(
                    key=f"http:{it.get('id') or slug or title}:{num}:{price}",
                    title=title,
                    number=num,
                    seller=seller,
                    price_ton=round(price, 2) if price else None,
                    market=str(it.get("market") or it.get("marketplace") or "market"),
                    attrs=[],
                    nft_url=_build_nft_url(slug, title, num),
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
                return r.status, (
                    await r.json(content_type=None) if r.status == 200 else None
                )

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
        sample = json.dumps(items[0], ensure_ascii=False)[:1000] if items else "пусто"
        return (
            f"HTTP: статус 200, записей {len(items)}, распознано {len(self.parse(data))}\n"
            f"Пример: {html.escape(sample)}"
        )


# ====================== РАССЫЛКА ЛОТОВ ======================
def _write_url(username: str) -> str:
    clean = username.lstrip("@")
    return f"https://t.me/{clean}?text={quote(WRITE_TEMPLATE_TEXT)}"


def format_listing(l: Listing) -> str:
    name = f"{l.title} #{l.number}" if l.number else l.title
    owner = f"@{html.escape(l.seller)}" if l.seller else "скрыт"
    url = l.nft_url or _build_nft_url("", l.title, l.number)
    lines: list[str] = []
    if l.is_cancelled:
        lines.append("⚠️ <b>Лот отменён / снят с продажи!</b>")
    lines.append(f"🎁 Подарок: <b>{html.escape(name)}</b>")
    if url:
        lines.append(f"🔗 Лот:\n{url}")
    lines.append(f"👤 Владелец: {owner}")
    return "\n".join(lines)


def kb_listing(l: Listing) -> InlineKeyboardMarkup | None:
    url = l.nft_url or _build_nft_url("", l.title, l.number)
    rows: list[list[InlineKeyboardButton]] = []
    if l.seller:
        rows.append([
            InlineKeyboardButton(text="Написать", url=_write_url(l.seller))
        ])
    bottom: list[InlineKeyboardButton] = []
    if l.seller:
        bottom.append(
            InlineKeyboardButton(
                text="Владелец", url=f"https://t.me/{l.seller.lstrip('@')}"
            )
        )
    if url:
        bottom.append(InlineKeyboardButton(text="NFT-подарок", url=url))
    if bottom:
        rows.append(bottom)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def send_listing(user_id: int, l: Listing) -> bool:
    url = l.nft_url or _build_nft_url("", l.title, l.number)
    try:
        await bot.send_message(
            user_id,
            format_listing(l),
            reply_markup=kb_listing(l),
            link_preview_options=LinkPreviewOptions(
                is_disabled=not bool(url),
                show_above_text=False,
            ),
        )
        return True
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after)
        return await send_listing(user_id, l)
    except TelegramForbiddenError:
        db("UPDATE users SET live_on=0 WHERE user_id=?", (user_id,))
        return False
    except TelegramBadRequest as e:
        logging.warning(f"[SEND] {user_id}: {e}")
        return False


async def broadcast(listings: list[Listing]):
    users = db("SELECT user_id FROM users WHERE live_on=1 AND is_banned=0", many=True)
    for (uid,) in users:
        if not has_sub(uid)[0]:
            db("UPDATE users SET live_on=0 WHERE user_id=?", (uid,))
            continue
        prefs = get_prefs(uid)
        matched = [l for l in listings if matches(l, prefs)]
        if not matched:
            continue
        sent_count = 0
        for l in matched:
            if not get_prefs(uid)["live"]:
                break
            if await send_listing(uid, l):
                sent_count += 1
            await asyncio.sleep(SEND_DELAY)
        logging.info(f"[BROADCAST] user={uid}: отправлено {sent_count}/{len(matched)}")


async def poller():
    global PREV_ACTIVE_LISTINGS
    if not SOURCES:
        logging.warning(
            "[POLL] Источники не подключены: укажите TG_API_ID+TG_API_HASH или LISTINGS_URL."
        )
        return
    logging.info("[POLL] Live-трекер запущен.")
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

            cancelled_items: list[Listing] = []
            if warm and PREV_ACTIVE_LISTINGS:
                for prev_key, prev_l in PREV_ACTIVE_LISTINGS.items():
                    if prev_key not in by_key:
                        c_item = Listing(
                            key=f"cancel:{prev_l.key}",
                            title=prev_l.title,
                            number=prev_l.number,
                            seller=prev_l.seller,
                            price_ton=prev_l.price_ton,
                            price_stars=prev_l.price_stars,
                            market=prev_l.market,
                            attrs=prev_l.attrs,
                            nft_url=prev_l.nft_url,
                            is_cancelled=True,
                        )
                        cancelled_items.append(c_item)
                if cancelled_items:
                    await asyncio.to_thread(record_cancelled, cancelled_items)

            PREV_ACTIVE_LISTINGS = by_key

            if warm and (new_keys or cancelled_items):
                to_send = [by_key[k] for k in new_keys] + cancelled_items
                logging.info(
                    f"[POLL] новых: {len(new_keys)}, отменённых: {len(cancelled_items)}"
                )
                await broadcast(to_send)
            elif not warm:
                warm = True
                logging.info(f"[POLL] прогрев: запомнено {len(by_key)} лотов")
        except Exception as e:
            logging.warning(f"[POLL] ошибка цикла: {e}")
        await asyncio.sleep(POLL_DELAY)


# ====================== КЛАВИАТУРЫ И ТЕКСТЫ ======================
def kb_welcome() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"💎 Оформить подписку ({SUB_PRICE})", callback_data="pay_menu"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎟 Активировать промокод", callback_data="enter_promo"
                )
            ],
        ]
    )


def kb_pay() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Я оплатил", callback_data="paid_confirm")],
            [InlineKeyboardButton(text="🔙 Назад", callback_data="back_start")],
        ]
    )


def kb_write_admin() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"✉️ Отправить чек @{ADMIN_USERNAME}",
                    url=f"https://t.me/{ADMIN_USERNAME}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔙 Вернуться к реквизитам", callback_data="pay_menu"
                )
            ],
        ]
    )


def kb_main(user_id: int) -> InlineKeyboardMarkup:
    live = get_prefs(user_id)["live"]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=(
                        "🔴 Live-поток: ВКЛ (стоп)"
                        if live
                        else "🟢 Запустить Live-поток"
                    ),
                    callback_data="live_toggle",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔍 Найти сейчас", callback_data="search_now"
                )
            ],
            [
                InlineKeyboardButton(
                    text="⚙️ Настройка фильтров", callback_data="menu_filters"
                )
            ],
            [
                InlineKeyboardButton(
                    text="👤 Мой профиль", callback_data="menu_profile"
                ),
                InlineKeyboardButton(text="🎟 Промокод", callback_data="enter_promo"),
            ],
        ]
    )


def kb_filters() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💎 5–10 TON", callback_data="fl_preset:5_10"),
                InlineKeyboardButton(text="💎 10–30 TON", callback_data="fl_preset:10_30"),
                InlineKeyboardButton(text="💎 30–500 TON", callback_data="fl_preset:30_500"),
            ],
            [
                InlineKeyboardButton(text="📉 Цена от (TON)", callback_data="fl_min"),
                InlineKeyboardButton(text="📈 Цена до (TON)", callback_data="fl_max"),
            ],
            [
                InlineKeyboardButton(
                    text="🎁 Выбрать NFT-коллекции", callback_data="fl_cols_page:0"
                )
            ],
            [
                InlineKeyboardButton(
                    text="✍️ Ввести коллекции текстом", callback_data="fl_cols_text"
                )
            ],
            [
                InlineKeyboardButton(
                    text="♻️ Сбросить все фильтры", callback_data="fl_reset"
                )
            ],
            [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="back_start")],
        ]
    )


def kb_collections_picker(user_id: int, page: int = 0) -> InlineKeyboardMarkup:
    selected_norms = {_norm(c) for c in get_selected_cols(user_id)}
    total = len(KNOWN_COLLECTIONS)
    max_page = max(0, (total - 1) // COLS_PER_PAGE)
    page = max(0, min(page, max_page))
    start = page * COLS_PER_PAGE
    chunk = KNOWN_COLLECTIONS[start : start + COLS_PER_PAGE]

    rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []
    for idx, name in enumerate(chunk, start=start):
        is_on = _norm(name) in selected_norms
        label = f"{'✅' if is_on else '▫️'} {name}"
        pair.append(
            InlineKeyboardButton(text=label, callback_data=f"fl_col_tog:{idx}:{page}")
        )
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text="◀️ Назад", callback_data=f"fl_cols_page:{page - 1}"
            )
        )
    nav.append(
        InlineKeyboardButton(text=f"📄 {page + 1}/{max_page + 1}", callback_data="noop")
    )
    if page < max_page:
        nav.append(
            InlineKeyboardButton(
                text="Вперёд ▶️", callback_data=f"fl_cols_page:{page + 1}"
            )
        )
    rows.append(nav)

    rows.append([
        InlineKeyboardButton(
            text="🌐 Выбрать все (сбросить)", callback_data=f"fl_col_all:{page}"
        ),
        InlineKeyboardButton(text="✅ Готово", callback_data="menu_filters"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


TEXT_BANNED = "<b>🚫 Ваш доступ к боту заблокирован.</b>"
TEXT_NO_SUB = (
    "<b>🔒 Доступ только по активной подписке</b>\n\n"
    "Оформите подписку, чтобы получать новые NFT-лоты в реальном времени и"
    " настраивать фильтры.\n\n"
    f"⏳ Срок действия: <b>{SUB_DAYS} дней</b>\n"
    f"💎 Стоимость: <b>{SUB_PRICE}</b>"
)
TEXT_START_UNPAID = (
    "<b>⚡ Добро пожаловать в Live-трекер NFT-подарков!</b>\n\n"
    "Ловите редкие и выгодные NFT-подарки сразу в момент выставления на"
    " продажу:\n"
    "• 🎁 Мгновенные уведомления о новых и снятых лотах\n"
    "• 👤 Прямая ссылка на продавца и карточку подарка\n"
    "• ⚙️ Гибкие фильтры по цене в TON и всем NFT-коллекциям\n\n"
    f"🔑 <b>Подписка на {SUB_DAYS} дней — {SUB_PRICE}</b>\n"
    "Выберите действие ниже 👇"
)
TEXT_PAY = (
    f"<b>💎 Оформление подписки на {SUB_DAYS} дней</b>\n\n"
    f"Переведите ровно <b>{SUB_PRICE}</b> в сети <b>TON</b> на кошелёк:\n\n"
    f"<code>{WALLET_ADDRESS}</code>\n"
    "<i>(нажмите на адрес, чтобы скопировать)</i>\n\n"
    "📌 <b>Как активировать доступ:</b>\n"
    "1. Выполните перевод и сохраните скриншот или хэш транзакции.\n"
    "2. Нажмите кнопку <b>«✅ Я оплатил»</b> ниже.\n"
    f"3. Отправьте чек в личные сообщения <b>@{ADMIN_USERNAME}</b>."
)
TEXT_PAID = (
    "<b>⏳ Заявка на проверку оплаты создана!</b>\n\n"
    f"Отправьте скриншот перевода администратору 👉 <b>@{ADMIN_USERNAME}</b>\n\n"
    "<i>Сразу после проверки бот откроет вам полный доступ к трекеру.</i>"
)


def main_text(user_id: int) -> str:
    p = get_prefs(user_id)
    live = p["live"]
    status = (
        f"🟢 <b>ВКЛЮЧЁН</b> — шаг отправки <b>{SEND_DELAY:g} сек</b>"
        if live
        else "⚪ <b>ВЫКЛЮЧЕН</b> — нажмите кнопку ниже или напишите <code>стоп</code>"
    )
    mx = "без лимита" if p["max"] >= MAX_PRICE_DEFAULT else f"{p['max']:g} TON"
    cols = p["cols"] or "все коллекции"
    return (
        "<b>⚡ Live-трекер NFT-подарков</b>\n\n"
        "✅ Подписка: <b>Активна</b>\n"
        f"📡 Статус потока: {status}\n\n"
        "<b>Текущие фильтры:</b>\n"
        f"• Диапазон: <b>{p['min']:g} — {mx}</b>\n"
        f"• Коллекции: <b>{html.escape(cols)}</b>"
    )


def filters_text(user_id: int) -> str:
    p = get_prefs(user_id)
    mx = "без лимита" if p["max"] >= MAX_PRICE_DEFAULT else f"{p['max']:g} TON"
    cols = p["cols"] or "все коллекции"
    return (
        "<b>⚙️ Настройка фильтров Live-потока</b>\n\n"
        f"• 📉 Цена от: <b>{p['min']:g} TON</b>\n"
        f"• 📈 Цена до: <b>{mx}</b>\n"
        f"• 🎁 Коллекции: <b>{html.escape(cols)}</b>\n\n"
        "<i>Быстрые диапазоны: 5–10, 10–30, 30–500 TON. Кнопка или «стоп» — пауза.</i>"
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


async def _do_stop(m: types.Message, state: FSMContext):
    await state.clear()
    register_user(m.from_user.id, m.from_user.username)
    if await guard_msg(m):
        return
    if not has_sub(m.from_user.id)[0]:
        await m.answer(TEXT_NO_SUB, reply_markup=kb_welcome())
        return
    set_live_state(m.from_user.id, False)
    await m.answer(
        "🛑 <b>Live-поток остановлен.</b>\n\n"
        "Новые лоты больше не будут приходить, пока не включишь поток снова.",
        reply_markup=kb_main(m.from_user.id),
    )


# ====================== ХЭНДЛЕРЫ ПОЛЬЗОВАТЕЛЕЙ ======================
@dp.callback_query(F.data == "noop")
async def cb_noop(c: types.CallbackQuery):
    await c.answer()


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


@dp.message(Command("stop"))
@dp.message(F.text.casefold().in_({"стоп", "stop"}))
async def cmd_stop(m: types.Message, state: FSMContext):
    await _do_stop(m, state)


@dp.callback_query(F.data == "back_start")
async def cb_back(c: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if await guard_cb(c):
        return
    if has_sub(c.from_user.id)[0]:
        try:
            await c.message.edit_text(
                main_text(c.from_user.id), reply_markup=kb_main(c.from_user.id)
            )
        except TelegramBadRequest:
            await c.message.answer(
                main_text(c.from_user.id), reply_markup=kb_main(c.from_user.id)
            )
    else:
        try:
            await c.message.edit_text(TEXT_START_UNPAID, reply_markup=kb_welcome())
        except TelegramBadRequest:
            await c.message.answer(TEXT_START_UNPAID, reply_markup=kb_welcome())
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
async def fsm_promo_code(m: types.Message, state: FSMContext):
    if (m.text or "").strip().casefold() in {"стоп", "stop", "/stop"}:
        await _do_stop(m, state)
        return
    await state.clear()
    register_user(m.from_user.id, m.from_user.username)
    if await guard_msg(m):
        return
    ok, text = apply_promo(m.from_user.id, m.text or "")
    await m.answer(text, reply_markup=kb_main(m.from_user.id) if ok else kb_welcome())


@dp.callback_query(F.data == "live_toggle")
async def cb_live_toggle(c: types.CallbackQuery):
    if await guard_cb(c) or await need_sub(c):
        return
    cur = get_prefs(c.from_user.id)["live"]
    new_val = 0 if cur else 1
    set_live_state(c.from_user.id, bool(new_val))
    new_text = main_text(c.from_user.id)
    new_kb = kb_main(c.from_user.id)
    try:
        await c.message.edit_text(new_text, reply_markup=new_kb)
    except TelegramBadRequest:
        await c.message.answer(new_text, reply_markup=new_kb)
    await c.answer("Live-поток включён" if new_val else "Live-поток остановлен")


@dp.callback_query(F.data == "search_now")
async def cb_search_now(c: types.CallbackQuery):
    if await guard_cb(c) or await need_sub(c):
        return
    if not SOURCES:
        await c.answer("Источник лотов не подключён", show_alert=True)
        await c.message.answer(
            "❌ Источник лотов не подключён, искать нечего. Проверьте запуск бота"
            " (TG_API_ID / TG_API_HASH) и строку <code>[INIT]</code> в логе."
        )
        return

    await c.answer("Ищу лоты…")
    prefs = get_prefs(c.from_user.id)

    listings = list(PREV_ACTIVE_LISTINGS.values())
    if not listings:
        for src in SOURCES:
            try:
                listings += await src.fetch()
            except Exception as e:
                logging.warning(f"[SEARCH] источник {src.name}: {e}")

    found = [l for l in listings if matches(l, prefs)]
    if not found:
        await c.message.answer(
            "😕 По вашим фильтрам лотов сейчас нет.\n"
            "Расширьте диапазон цены или сбросьте коллекции в «⚙️ Настройка фильтров»."
        )
        return

    found.sort(key=lambda l: (l.price_ton is None, l.price_ton or 0))
    shown = found[:SEARCH_NOW_LIMIT]
    await c.message.answer(
        f"🔍 Найдено лотов: <b>{len(found)}</b>. Показываю первые {len(shown)}:"
    )
    for l in shown:
        await send_listing(c.from_user.id, l)
        await asyncio.sleep(SEND_DELAY)


@dp.callback_query(F.data == "menu_filters")
async def cb_menu_filters(c: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if await guard_cb(c) or await need_sub(c):
        return
    await c.message.edit_text(filters_text(c.from_user.id), reply_markup=kb_filters())
    await c.answer()


@dp.callback_query(F.data.startswith("fl_preset:"))
async def cb_fl_preset(c: types.CallbackQuery):
    if await guard_cb(c) or await need_sub(c):
        return
    key = c.data.split(":", 1)[1]
    preset = TON_PRESETS.get(key)
    if not preset:
        await c.answer("Неизвестный диапазон", show_alert=True)
        return
    mn, mx, label = preset
    set_price_range(c.from_user.id, mn, mx)
    set_live_state(c.from_user.id, True)
    await c.message.edit_text(
        f"✅ Выбран диапазон <b>{label}</b>, Live-поток включён.\n\n"
        + filters_text(c.from_user.id),
        reply_markup=kb_filters(),
    )
    await c.answer(label)


@dp.callback_query(F.data == "fl_min")
async def cb_fl_min(c: types.CallbackQuery, state: FSMContext):
    if await guard_cb(c) or await need_sub(c):
        return
    await state.set_state(FilterStates.waiting_min)
    await c.message.answer("📉 Введите минимальную цену в TON (например <code>5</code>):")
    await c.answer()


@dp.message(FilterStates.waiting_min)
async def fsm_fl_min(m: types.Message, state: FSMContext):
    if (m.text or "").strip().casefold() in {"стоп", "stop", "/stop"}:
        await _do_stop(m, state)
        return
    if await guard_msg(m):
        await state.clear()
        return
    try:
        val = float((m.text or "").replace(",", ".").strip())
        if val < 0:
            raise ValueError
    except ValueError:
        await m.answer("❌ Введите корректное неотрицательное число, например <code>5</code>.")
        return
    await state.clear()
    cur = get_prefs(m.from_user.id)
    max_val = cur["max"] if cur["max"] >= val else MAX_PRICE_DEFAULT
    set_price_range(m.from_user.id, val, max_val)
    await m.answer(
        f"✅ Минимальная цена: <b>{val:g} TON</b>\n\n" + filters_text(m.from_user.id),
        reply_markup=kb_filters(),
    )


@dp.callback_query(F.data == "fl_max")
async def cb_fl_max(c: types.CallbackQuery, state: FSMContext):
    if await guard_cb(c) or await need_sub(c):
        return
    await state.set_state(FilterStates.waiting_max)
    await c.message.answer(
        "📈 Введите максимальную цену в TON (или <code>0</code> / <code>inf</code> без лимита):"
    )
    await c.answer()


@dp.message(FilterStates.waiting_max)
async def fsm_fl_max(m: types.Message, state: FSMContext):
    if (m.text or "").strip().casefold() in {"стоп", "stop", "/stop"}:
        await _do_stop(m, state)
        return
    if await guard_msg(m):
        await state.clear()
        return
    raw = (m.text or "").replace(",", ".").strip().lower()
    if raw in {"0", "inf", "без лимита", "нет"}:
        val = MAX_PRICE_DEFAULT
    else:
        try:
            val = float(raw)
            if val < 0:
                raise ValueError
        except ValueError:
            await m.answer("❌ Введите число или <code>0</code> для снятия лимита.")
            return
    await state.clear()
    cur = get_prefs(m.from_user.id)
    min_val = min(cur["min"], val) if val < MAX_PRICE_DEFAULT else cur["min"]
    set_price_range(m.from_user.id, min_val, val)
    await m.answer(filters_text(m.from_user.id), reply_markup=kb_filters())


@dp.callback_query(F.data.startswith("fl_cols_page:"))
async def cb_fl_cols_page(c: types.CallbackQuery):
    if await guard_cb(c) or await need_sub(c):
        return
    page = int(c.data.split(":", 1)[1])
    await c.message.edit_text(
        "🎁 Выберите NFT-коллекции (нажмите для переключения):",
        reply_markup=kb_collections_picker(c.from_user.id, page),
    )
    await c.answer()


@dp.callback_query(F.data.startswith("fl_col_tog:"))
async def cb_fl_col_tog(c: types.CallbackQuery):
    if await guard_cb(c) or await need_sub(c):
        return
    _, idx_s, page_s = c.data.split(":")
    idx = int(idx_s)
    page = int(page_s)
    if 0 <= idx < len(KNOWN_COLLECTIONS):
        name = KNOWN_COLLECTIONS[idx]
        cur = get_selected_cols(c.from_user.id)
        norm_target = _norm(name)
        if any(_norm(x) == norm_target for x in cur):
            cur = [x for x in cur if _norm(x) != norm_target]
        else:
            cur.append(name)
        set_selected_cols(c.from_user.id, cur)
    await c.message.edit_reply_markup(
        reply_markup=kb_collections_picker(c.from_user.id, page)
    )
    await c.answer()


@dp.callback_query(F.data.startswith("fl_col_all:"))
async def cb_fl_col_all(c: types.CallbackQuery):
    if await guard_cb(c) or await need_sub(c):
        return
    page = int(c.data.split(":", 1)[1])
    set_selected_cols(c.from_user.id, [])
    await c.message.edit_reply_markup(
        reply_markup=kb_collections_picker(c.from_user.id, page)
    )
    await c.answer("Выбраны все коллекции")


@dp.callback_query(F.data == "fl_cols_text")
async def cb_fl_cols_text(c: types.CallbackQuery, state: FSMContext):
    if await guard_cb(c) or await need_sub(c):
        return
    await state.set_state(FilterStates.waiting_cols)
    await c.message.answer(
        "✍️ Введите названия коллекций через запятую (или <code>все</code> для сброса):"
    )
    await c.answer()


@dp.message(FilterStates.waiting_cols)
async def fsm_fl_cols(m: types.Message, state: FSMContext):
    if (m.text or "").strip().casefold() in {"стоп", "stop", "/stop"}:
        await _do_stop(m, state)
        return
    await state.clear()
    if await guard_msg(m):
        return
    raw = (m.text or "").strip()
    if raw.casefold() in {"все", "all", "-", "сброс"}:
        set_selected_cols(m.from_user.id, [])
    else:
        set_selected_cols(m.from_user.id, [x.strip() for x in raw.split(",") if x.strip()])
    await m.answer(filters_text(m.from_user.id), reply_markup=kb_filters())


@dp.callback_query(F.data == "fl_reset")
async def cb_fl_reset(c: types.CallbackQuery):
    if await guard_cb(c) or await need_sub(c):
        return
    set_price_range(c.from_user.id, 0.0, MAX_PRICE_DEFAULT)
    set_selected_cols(c.from_user.id, [])
    await c.message.edit_text(
        "♻️ Фильтры сброшены.\n\n" + filters_text(c.from_user.id),
        reply_markup=kb_filters(),
    )
    await c.answer("Сброшено")


@dp.callback_query(F.data == "menu_profile")
async def cb_profile(c: types.CallbackQuery):
    if await guard_cb(c):
        return
    ok, until = has_sub(c.from_user.id)
    sub_line = f"до <b>{until}</b>" if ok and until else "<b>неактивна</b>"
    await c.message.edit_text(
        f"👤 <b>Профиль</b>\n\nID: <code>{c.from_user.id}</code>\nПодписка: {sub_line}",
        reply_markup=kb_main(c.from_user.id),
    )
    await c.answer()


# ====================== АДМИН-КОМАНДЫ ======================
def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


@dp.message(Command("give"))
async def cmd_give(m: types.Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    parts = (command.args or "").split()
    if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
        await m.answer("Использование: <code>/give USER_ID ДНИ</code>")
        return
    uid, days = int(parts[0]), int(parts[1])
    until = extend_sub(uid, days)
    await m.answer(f"✅ Пользователю <code>{uid}</code> выдано {days} дн. (до <b>{until}</b>).")


@dp.message(Command("revoke"))
async def cmd_revoke(m: types.Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    uid_s = (command.args or "").strip()
    if not uid_s.isdigit():
        await m.answer("Использование: <code>/revoke USER_ID</code>")
        return
    revoke_sub(int(uid_s))
    await m.answer(f"🚫 Подписка пользователя <code>{uid_s}</code> отозвана.")


@dp.message(Command("ban"))
async def cmd_ban(m: types.Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    uid_s = (command.args or "").strip()
    if not uid_s.isdigit():
        await m.answer("Использование: <code>/ban USER_ID</code>")
        return
    set_ban(int(uid_s), True)
    await m.answer(f"🔨 Пользователь <code>{uid_s}</code> заблокирован.")


@dp.message(Command("unban"))
async def cmd_unban(m: types.Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    uid_s = (command.args or "").strip()
    if not uid_s.isdigit():
        await m.answer("Использование: <code>/unban USER_ID</code>")
        return
    set_ban(int(uid_s), False)
    await m.answer(f"✅ Пользователь <code>{uid_s}</code> разблокирован.")


@dp.message(Command("promo_new"))
async def cmd_promo_new(m: types.Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    parts = (command.args or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer("Использование: <code>/promo_new КОД ДНИ [ЛИМИТ]</code>")
        return
    code = parts[0]
    days = int(parts[1])
    uses = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 100
    saved = create_promo(code, days, uses)
    await m.answer(f"✅ Промокод <code>{saved}</code>: {days} дн., активаций: {uses}.")


@dp.message(Command("stats"))
async def cmd_stats(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    total_u = db("SELECT COUNT(*) FROM users", one=True)[0]
    live_u = db("SELECT COUNT(*) FROM users WHERE live_on=1", one=True)[0]
    canc_cnt = db("SELECT COUNT(*) FROM cancelled_listings", one=True)[0]
    await m.answer(
        f"📊 <b>Статистика</b>\n\n"
        f"Пользователей: <b>{total_u}</b>\n"
        f"Live-поток включён: <b>{live_u}</b>\n"
        f"Снятых/отменённых лотов зафиксировано: <b>{canc_cnt}</b>\n"
        f"Коллекций известно: <b>{len(KNOWN_COLLECTIONS)}</b>"
    )


@dp.message(Command("debug_source"))
async def cmd_debug_source(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    if not SOURCES:
        await m.answer("Источники не подключены.")
        return
    parts = []
    for src in SOURCES:
        try:
            parts.append(await src.debug())
        except Exception as e:
            parts.append(f"{src.name}: ошибка {html.escape(str(e))}")
    await m.answer("\n\n".join(parts)[:3900])


# ====================== ЗАПУСК ======================
async def init_sources():
    global TG_CLIENT
    SOURCES.clear()
    if TG_API_ID and TG_API_HASH and TG_SESSION:
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        if TG_SESSION == "tracker_session":
            client = TelegramClient("tracker_session", TG_API_ID, TG_API_HASH)
        else:
            client = TelegramClient(StringSession(TG_SESSION), TG_API_ID, TG_API_HASH)
        await client.start()
        TG_CLIENT = client
        src = TelegramResaleSource(client)
        await src.refresh()
        SOURCES.append(src)
        logging.info("[INIT] Подключён TelegramResaleSource (Telethon).")

    if LISTINGS_URL:
        SOURCES.append(HttpSource())
        logging.info("[INIT] Подключён HttpSource.")


async def main():
    init_db()
    await init_sources()
    poll_task = asyncio.create_task(poller())
    try:
        await dp.start_polling(bot)
    finally:
        poll_task.cancel()
        if TG_CLIENT is not None:
            await TG_CLIENT.disconnect()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
