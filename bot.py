import asyncio
import csv
import io
import logging
import os
import time
from collections import defaultdict, deque

import requests
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import BufferedInputFile, Message
from bs4 import BeautifulSoup

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/120.0 Safari/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9",
}

CARD_CANDIDATES = [
    ".product-card", ".product-item", ".catalog-item",
    ".card", ".item", "[data-product]", "article",
]

RATE_LIMIT = 3
RATE_WINDOW = 60

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler("bot.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("pricebot")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

hits = defaultdict(deque)
known_users = set()


def rate_ok(user_id: int) -> bool:
    now = time.time()
    q = hits[user_id]
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        return False
    q.append(now)
    return True


async def notify_admin(text: str):
    if not ADMIN_ID:
        return
    try:
        await bot.send_message(ADMIN_ID, text)
    except Exception as e:
        log.warning("Не смог уведомить админа: %s", e)


def guess_card_selector(soup):
    for sel in CARD_CANDIDATES:
        if len(soup.select(sel)) >= 3:
            return sel
    return None


def scrape(url: str):
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    card_sel = guess_card_selector(soup)
    if not card_sel:
        return None, []

    rows = []
    for card in soup.select(card_sel):
        text = card.get_text(" ", strip=True)
        link = card.select_one("a")
        rows.append({
            "text": text[:200],
            "url": link["href"] if link and link.has_attr("href") else "",
        })
    return card_sel, rows


def to_csv_bytes(rows):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=["text", "url"])
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


@dp.message(CommandStart())
async def start(message: Message):
    u = message.from_user
    if u.id not in known_users:
        known_users.add(u.id)
        log.info("Новый пользователь %s (@%s)", u.id, u.username)
        await notify_admin(
            f"Новый пользователь\n"
            f"id: {u.id}\n"
            f"username: @{u.username or '—'}\n"
            f"имя: {u.full_name}"
        )
    await message.answer(
        "Привет. Пришли ссылку на каталог магазина — соберу товары в CSV.\n\n"
        "Лимит: 3 запроса в минуту."
    )


@dp.message(F.text.startswith("http"))
async def handle_url(message: Message):
    u = message.from_user
    url = message.text.strip()

    if not rate_ok(u.id):
        log.warning("Лимит превышен: %s", u.id)
        await message.answer("Слишком часто. Подожди минуту.")
        return

    status = await message.answer("Загружаю страницу...")
    started = time.time()

    try:
        card_sel, rows = await asyncio.to_thread(scrape, url)
    except Exception as e:
        log.error("Ошибка парсинга %s: %s", url, e)
        await status.edit_text(f"Не смог открыть страницу.\n\n{e}")
        await notify_admin(
            f"Ошибка парсинга\n"
            f"пользователь: {u.id} (@{u.username or '—'})\n"
            f"url: {url}\n"
            f"ошибка: {e}"
        )
        return

    elapsed = round(time.time() - started, 1)

    if not rows:
        log.warning("Нестандартный сайт: %s", url)
        await status.edit_text(
            "Карточки товаров не нашлись. Сайт нестандартный — "
            "нужна ручная настройка."
        )
        await notify_admin(
            f"Нестандартный сайт\n"
            f"пользователь: {u.id} (@{u.username or '—'})\n"
            f"url: {url}"
        )
        return

    await status.edit_text(f"Нашёл {len(rows)} позиций. Собираю файл...")

    file = BufferedInputFile(to_csv_bytes(rows), filename="prices.csv")
    await message.answer_document(
        file,
        caption=f"Готово: {len(rows)} позиций",
    )
    await status.delete()

    log.info(
        "OK user=%s url=%s rows=%s sel=%s time=%ss",
        u.id, url, len(rows), card_sel, elapsed,
    )


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
