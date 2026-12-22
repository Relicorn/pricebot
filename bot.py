import asyncio
import csv
import io
import logging
import os
import re
import time
from collections import defaultdict, deque
from urllib.parse import urljoin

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
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

CARD_CANDIDATES = [
    "[data-product-id]", "[data-sku]", "[data-item-id]",
    ".product-card", ".product-item", ".product",
    ".catalog-item", ".goods-item", ".card-item",
    ".item-card", ".product-tile", ".product-preview",
    "article", "li.item",
]

BADGE_WORDS = {
    "хит продаж", "новинка", "скидка", "акция", "распродажа",
    "бестселлер", "топ", "выбор редакции", "подарок", "эксклюзив",
    "предзаказ", "в наличии", "нет в наличии", "sale", "new", "hot",
}

PRICE_RE = re.compile(
    r"(\d[\d\s\u00a0.,]*)\s*(?:₽|руб\.?|р\.|rub|\$|€|£|usd|eur)",
    re.IGNORECASE,
)
PRICE_RE_REV = re.compile(
    r"(?:₽|\$|€|£)\s*(\d[\d\s\u00a0.,]*)",
    re.IGNORECASE,
)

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


def clean_price(raw: str) -> str:
    digits = re.sub(r"[^\d.,]", "", raw)
    digits = digits.replace(",", ".")
    parts = digits.split(".")
    if len(parts) > 2:
        digits = "".join(parts[:-1]) + "." + parts[-1]
    return digits


def find_price(text: str) -> str:
    m = PRICE_RE.search(text) or PRICE_RE_REV.search(text)
    if not m:
        return ""
    return clean_price(m.group(1))


def is_badge(text: str) -> bool:
    t = text.strip().lower()
    return t in BADGE_WORDS or len(t) < 4


def find_title(card, fallback_text: str) -> str:
    link = card.find("a", title=True)
    if link:
        t = link["title"].strip()
        if t and not is_badge(t):
            return t

    for tag in ("h1", "h2", "h3", "h4"):
        for el in card.find_all(tag):
            t = (el.get("title") or el.get_text(" ", strip=True)).strip()
            if t and not is_badge(t):
                return t

    img = card.find("img", alt=True)
    if img:
        t = img["alt"].strip()
        if t and not is_badge(t):
            return t

    text = re.sub(r"\s+", " ", fallback_text).strip()
    return text[:120]


def find_link(card, base_url: str) -> str:
    a = card.find("a", href=True)
    if not a:
        return ""
    return urljoin(base_url, a["href"])


def guess_card_selector(soup):
    best, best_count = None, 0
    for sel in CARD_CANDIDATES:
        try:
            found = soup.select(sel)
        except Exception:
            continue
        if len(found) > best_count:
            best, best_count = sel, len(found)
    if best_count >= 3:
        return best, best_count
    return None, 0


def scrape(url: str):
    resp = requests.get(url, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    resp.encoding = resp.apparent_encoding or "utf-8"

    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    card_sel, count = guess_card_selector(soup)
    if not card_sel:
        return None, []

    rows = []
    seen = set()
    for card in soup.select(card_sel):
        text = card.get_text(" ", strip=True)
        if len(text) < 5:
            continue

        title = find_title(card, text)
        if is_badge(title):
            continue

        price = find_price(text)
        link = find_link(card, url)

        key = (title, price)
        if key in seen:
            continue
        seen.add(key)

        rows.append({
            "title": title,
            "price": price,
            "url": link,
        })

    return card_sel, rows


def to_csv_bytes(rows):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=["title", "price", "url"])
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

    with_price = sum(1 for r in rows if r["price"])
    await status.edit_text(
        f"Нашёл {len(rows)} позиций, из них с ценой {with_price}. Собираю файл..."
    )

    file = BufferedInputFile(to_csv_bytes(rows), filename="prices.csv")
    await message.answer_document(
        file,
        caption=f"Готово: {len(rows)} позиций, с ценой {with_price}",
    )
    await status.delete()

    log.info(
        "OK user=%s url=%s rows=%s priced=%s sel=%s time=%ss",
        u.id, url, len(rows), with_price, card_sel, elapsed,
    )


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
