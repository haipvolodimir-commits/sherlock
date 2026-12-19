import asyncio
import logging
import os
import sqlite3
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8707914987"))
DB_PATH = os.getenv("DB_PATH", "sherlock.sqlite3")

# SQLite database: all data is stored locally; no private databases are queried.
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY, username TEXT,
            credits INTEGER NOT NULL DEFAULT 2,
            referred_by INTEGER, joined_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS searches(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
            query TEXT, result_count INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS promos(
            code TEXT PRIMARY KEY, credits INTEGER NOT NULL,
            max_uses INTEGER NOT NULL, uses INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS promo_uses(
            user_id INTEGER, code TEXT, PRIMARY KEY(user_id, code)
        );
        CREATE TABLE IF NOT EXISTS referrals(
            referrer_id INTEGER, referred_id INTEGER UNIQUE,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)


def add_user(user_id, username, referrer=None):
    with db() as con:
        if con.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone():
            con.execute("UPDATE users SET username=? WHERE user_id=?", (username, user_id))
            return False
        valid_ref = None
        if referrer and referrer != user_id and con.execute(
            "SELECT 1 FROM users WHERE user_id=?", (referrer,)
        ).fetchone():
            valid_ref = referrer
        con.execute("INSERT INTO users(user_id,username,referred_by) VALUES(?,?,?)",
                    (user_id, username, valid_ref))
        if valid_ref:
            con.execute("INSERT OR IGNORE INTO referrals(referrer_id,referred_id) VALUES(?,?)",
                        (valid_ref, user_id))
            con.execute("UPDATE users SET credits=credits+1 WHERE user_id=?", (valid_ref,))
        return True


def get_user(user_id):
    with db() as con:
        return con.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


def consume_credit(user_id):
    with db() as con:
        cur = con.execute("UPDATE users SET credits=credits-1 WHERE user_id=? AND credits>0", (user_id,))
        return cur.rowcount == 1


def create_promo(code, credits, max_uses):
    with db() as con:
        con.execute("INSERT OR REPLACE INTO promos(code,credits,max_uses,uses,active) VALUES(?,?,?,0,1)",
                    (code.upper(), credits, max_uses))


def redeem_promo(user_id, code):
    with db() as con:
        promo = con.execute("SELECT * FROM promos WHERE code=? AND active=1", (code.upper(),)).fetchone()
        if not promo or promo["uses"] >= promo["max_uses"]:
            return "invalid"
        try:
            con.execute("INSERT INTO promo_uses(user_id,code) VALUES(?,?)", (user_id, code.upper()))
        except sqlite3.IntegrityError:
            return "used"
        con.execute("UPDATE promos SET uses=uses+1 WHERE code=?", (code.upper(),))
        con.execute("UPDATE users SET credits=credits+? WHERE user_id=?", (promo["credits"], user_id))
        return promo["credits"]


async def search_public_username(username):
    term = username.lstrip("@").strip()
    if not term or len(term) > 64 or any(ch.isspace() for ch in term):
        raise ValueError("Invalid username")
    url = "https://html.duckduckgo.com/html/?q=" + quote('"' + term + '"')
    headers = {"User-Agent": "Mozilla/5.0 (compatible; PublicUsernameSearch/1.0)"}
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers=headers) as client:
        response = await client.get(url)
        response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    results = []
    for item in soup.select(".result"):
        a = item.select_one(".result__a")
        snippet = item.select_one(".result__snippet")
        if not a:
            continue
        href = a.get("href", "")
        if href.startswith("http"):
            results.append((a.get_text(" ", strip=True)[:180], href,
                            snippet.get_text(" ", strip=True)[:350] if snippet else ""))
        if len(results) >= 8:
            break
    return results


class PromoState(StatesGroup):
    waiting_code = State()


def menu_text(credits):
    return ("<b>SHERLOCK | Главное меню</b>\n\n"
            f"🔎 Доступно запросов: <b>{credits}</b>\n\n"
            "Отправь публичный username в формате <code>@example</code>, "
            "чтобы найти открытые страницы и упоминания.\n\n"
            "/promo — активировать промокод\n/ref — реферальная ссылка\n/me — баланс")


async def main():
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise RuntimeError("Добавь BOT_TOKEN в Railway → Variables")
    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())

    @dp.message(CommandStart())
    async def start(message: Message):
        ref = None
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) > 1 and parts[1].startswith("ref_"):
            try:
                ref = int(parts[1][4:])
            except ValueError:
                pass
        add_user(message.from_user.id, message.from_user.username, ref)
        await message.answer(menu_text(get_user(message.from_user.id)["credits"]))

    @dp.message(Command("me"))
    async def me(message: Message):
        if not get_user(message.from_user.id):
            add_user(message.from_user.id, message.from_user.username)
        await message.answer(menu_text(get_user(message.from_user.id)["credits"]))

    @dp.message(Command("ref"))
    async def referral(message: Message):
        bot_info = await message.bot.get_me()
        link = f"https://t.me/{bot_info.username}?start=ref_{message.from_user.id}"
        await message.answer("Твоя реферальная ссылка:\n" + link +
                             "\nЗа нового пользователя начисляется 1 запрос после первого запуска.")

    @dp.message(Command("promo"))
    async def promo_start(message: Message, state: FSMContext):
        await state.set_state(PromoState.waiting_code)
        await message.answer("Отправь промокод одним сообщением.")

    @dp.message(PromoState.waiting_code)
    async def promo_apply(message: Message, state: FSMContext):
        result = redeem_promo(message.from_user.id, (message.text or "").strip())
        await state.clear()
        if result == "invalid":
            await message.answer("Промокод недействителен или закончились активации.")
        elif result == "used":
            await message.answer("Ты уже активировал этот промокод.")
        else:
            await message.answer(f"Готово! Начислено запросов: {result}. Баланс: {get_user(message.from_user.id)['credits']}")

    @dp.message(Command("admin"))
    async def admin(message: Message):
        if message.from_user.id == ADMIN_ID:
            await message.answer("<b>SHERLOCK | Админ-панель</b>\n/stats — статистика\n"
                                 "/newpromo КОД ЗАПРОСЫ ЛИМИТ — создать промокод")

    @dp.message(Command("stats"))
    async def stats_cmd(message: Message):
        if message.from_user.id != ADMIN_ID:
            return
        with db() as con:
            users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            searches = con.execute("SELECT COUNT(*) FROM searches").fetchone()[0]
            refs = con.execute("SELECT COUNT(*) FROM referrals").fetchone()[0]
        await message.answer(f"Пользователей: {users}\nПоисков: {searches}\nРефералов: {refs}")

    @dp.message(Command("newpromo"))
    async def new_promo(message: Message):
        if message.from_user.id != ADMIN_ID:
            return
        parts = (message.text or "").split()
        if len(parts) != 4:
            await message.answer("Формат: /newpromo КОД КОЛИЧЕСТВО_ЗАПРОСОВ ЛИМИТ")
            return
        try:
            credits, limit = int(parts[2]), int(parts[3])
            if credits < 1 or limit < 1:
                raise ValueError
            create_promo(parts[1], credits, limit)
        except ValueError:
            await message.answer("Количество запросов и лимит должны быть положительными числами.")
            return
        await message.answer(f"Промокод <code>{parts[1].upper()}</code> создан: +{credits} запросов, активаций: {limit}.")

    @dp.message(F.text)
    async def search(message: Message):
        query = (message.text or "").strip()
        if query.startswith("/"):
            return
        if query.startswith("+") or query.replace(" ", "").isdigit():
            await message.answer("Поиск владельца номера и закрытых регистраций не поддерживается. Доступен поиск публичных упоминаний username.")
            return
        if not query.startswith("@"):
            await message.answer("Отправь username в формате @example.")
            return
        if not get_user(message.from_user.id):
            add_user(message.from_user.id, message.from_user.username)
        user = get_user(message.from_user.id)
        if user["credits"] <= 0:
            await message.answer("Бесплатные запросы закончились. Оплата пока не подключена.")
            return
        await message.answer("Ищу публичные упоминания username…")
        try:
            results = await search_public_username(query)
        except Exception:
            await message.answer("Поиск сейчас недоступен. Запрос не списан, попробуй позже.")
            return
        if not consume_credit(message.from_user.id):
            await message.answer("Не удалось списать запрос. Попробуй ещё раз.")
            return
        with db() as con:
            con.execute("INSERT INTO searches(user_id,query,result_count) VALUES(?,?,?)",
                        (message.from_user.id, query, len(results)))
        if results:
            body = "\n\n".join(f"{i}. <b>{title}</b>\n{url}\n{desc}" for i, (title, url, desc) in enumerate(results, 1))
        else:
            body = "Публичных совпадений в доступной поисковой выдаче не найдено."
        await message.answer(f"<b>Публичные упоминания: {query}</b>\n\n{body}\n\n"
                             f"Осталось запросов: <b>{get_user(message.from_user.id)['credits']}</b>\n"
                             "<i>Совпадение username не подтверждает, что страницы принадлежат одному человеку.</i>",
                             disable_web_page_preview=True)

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
