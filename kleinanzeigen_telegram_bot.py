#!/usr/bin/env python3
"""
Kleinanzeigen Wohnungs-Monitor → Telegram
=========================================
Периодически ищет новые объявления о сдаче квартир на Kleinanzeigen
и присылает уведомления в Telegram.

⚠️  ВНИМАНИЕ:
Kleinanzeigen в своих Nutzungsbedingungen запрещает автоматизированный
доступ (Crawler / Scraper). Использование этого бота — на ваш риск.
Рекомендуется интервал не чаще 1–2 минут, с джиттером.
Аккаунт при этом не нужен (только публичный поиск).

Как запустить:
1. Создайте бота у @BotFather → получите TOKEN
2. Напишите боту любое сообщение, узнайте свой chat_id (можно через @userinfobot)
3. Заполните CONFIG ниже
4. pip install -r requirements.txt
5. python kleinanzeigen_telegram_bot.py
   (при первом запуске скачает модели перевода de→en и en→ru, ~100-200 МБ)
"""

import asyncio
import json
import logging
import os
import random
import time
from datetime import datetime
from pathlib import Path

from kleinanzeigen_api import KleinanzeigenAPI
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, ContextTypes

# Перевод de → ru через Argos (офлайн, de→en→ru)
_translator_ready = False

def setup_translator():
    global _translator_ready
    if _translator_ready:
        return
    try:
        import argostranslate.package
        import argostranslate.translate
        argostranslate.package.update_package_index()
        available = argostranslate.package.get_available_packages()
        needed = [("de", "en"), ("en", "ru")]
        for from_c, to_c in needed:
            if not any(p.from_code == from_c and p.to_code == to_c for p in available):
                continue
            installed = argostranslate.package.get_installed_packages()
            if not any(p.from_code == from_c and p.to_code == to_c for p in installed):
                pkg = next(p for p in available if p.from_code == from_c and p.to_code == to_c)
                argostranslate.package.install_from_path(pkg.download())
                logger.info(f"Установлен перевод {from_c}→{to_c}")
        _translator_ready = True
    except Exception as e:
        logger.warning(f"Не удалось настроить перевод: {e}")

def translate_de_to_ru(text: str) -> str:
    if not text or not text.strip():
        return ""
    try:
        import argostranslate.translate
        # de → en → ru
        en = argostranslate.translate.translate(text, "de", "en")
        ru = argostranslate.translate.translate(en, "en", "ru")
        # Убираем HTML-теги, которые Telegram не любит
        import re
        ru = re.sub(r"<br\s*/?>", "\n", ru, flags=re.IGNORECASE)
        ru = re.sub(r"<[^>]+>", "", ru)
        return ru.strip()
    except Exception as e:
        logger.warning(f"Ошибка перевода: {e}")
        return ""

# ────────────────────────── CONFIG ──────────────────────────
CONFIG = {
    # Telegram
    "telegram_token": "9252326633:AAFDuuEXMzHM5Us0qjrC3lz32ULgzP2NWds",
    "chat_id": "792886666",

    # Поиск — Osnabrück 49074
    "location": "49074",               # центр Osnabrück
    "distance_km": 12,                 # весь город Osnabrück
    "max_price": 700,                  # макс. цена
    "min_rooms": 1,
    "max_rooms": None,                 # None = без ограничения
    "min_size": None,                  # плевать на площадь
    "exclude": [
        "wg", "wg-zimmer", "wg zimmer", "wohngemeinschaft",
        "student", "studenten", "studentenwohnung", "studenten-wg",
        "zwischenmiete", "untermiete", "tausch", "zur zwischenmiete",
    ],

    # Интервал проверки (секунды)
    "check_interval": 75,              # базовый интервал
    "jitter": 10,                      # случайный ± джиттер

    # Файл для хранения уже увиденных объявлений
    "seen_file": "seen_ads.json",

    # Заготовленный текст для ответа
    "reply_text": """Guten Tag,

ich interessiere mich für Ihre Wohnung in Osnabrück. Ich bin 27 Jahre alt, ledig, habe keine Kinder, bin Nichtraucher und habe keine Haustiere. Seit März 2025 bin ich in Paderborn berufstätig (netto ca. 2.100 € im Monat) und habe eine private Haftpflichtversicherung.

Gerne sende ich Ihnen Schufa, Gehaltsnachweise und eine Selbstauskunft zu.

Über einen Besichtigungstermin würde ich mich freuen.

Viele Grüße
Gheorghi
+49 176 74530935""",
}
# ─────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

SEEN_PATH = Path(CONFIG["seen_file"])


def load_seen() -> set:
    if SEEN_PATH.exists():
        try:
            return set(json.loads(SEEN_PATH.read_text(encoding="utf-8")))
        except Exception:
            return set()
    return set()


def save_seen(seen: set):
    SEEN_PATH.write_text(json.dumps(list(seen), ensure_ascii=False), encoding="utf-8")


def format_ad(ad) -> str:
    price = f"{ad.price} €" if ad.price else "Preis auf Anfrage"
    rooms = f"{ad.rooms} Zi." if ad.rooms else "?"
    size = f"{ad.size_m2} m²" if ad.size_m2 else "?"
    loc = f"{ad.zip_code or ''} {ad.city or ''}".strip()

    # Перевод отключён для скорости
    title_ru = ad.title
    desc = ad.description or ""
    desc_ru = ""

    text = (
        f"<b>{ad.title}</b>\n"
        f"💰 {price}  |  🛏 {rooms}  |  📐 {size}\n"
        f"📍 {loc}\n"
    )
    if desc:
        # Короткое описание на немецком (первые 400 символов)
        short_desc = desc[:400] + ("..." if len(desc) > 400 else "")
        text += f"\n📝 <b>Описание:</b>\n{short_desc}\n"
    text += f"\n🔗 <a href=\"{ad.url}\">Открыть объявление</a>"
    return text


async def send_notification(bot: Bot, ad):
    text = format_ad(ad)

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Открыть объявление", url=ad.url),
            InlineKeyboardButton("Мой текст", callback_data=f"reply_{ad.id}"),
        ]
    ])

    try:
        if ad.images:
            photo_url = ad.images[0]
            await bot.send_photo(
                chat_id=CONFIG["chat_id"],
                photo=photo_url,
                caption=text,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        else:
            await bot.send_message(
                chat_id=CONFIG["chat_id"],
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=False,
                reply_markup=keyboard,
            )
        logger.info(f"Отправлено: {ad.id} — {ad.title[:60]}")
    except Exception as e:
        logger.error(f"Ошибка отправки {ad.id}: {e}")
        try:
            await bot.send_message(
                chat_id=CONFIG["chat_id"],
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        except Exception as e2:
            logger.error(f"Fallback тоже не удался: {e2}")


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if query.data and query.data.startswith("reply_"):
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=CONFIG["reply_text"],
        )


async def search_loop(app: Application):
    api = KleinanzeigenAPI(rate_limit=1.0)
    seen = load_seen()
    logger.info(f"Загружено уже увиденных объявлений: {len(seen)}")

    # Приветствие
    try:
        await app.bot.send_message(
            chat_id=CONFIG["chat_id"],
            text="🏠 Kleinanzeigen Wohnungs-Monitor запущен.\n"
                 f"Локация: Osnabrück / 49074 (±{CONFIG['distance_km']} km, центр)\n"
                 f"Макс. цена: {CONFIG['max_price']} €\n"
                 f"Мин. комнат: {CONFIG['min_rooms']}\n"
                 "Исключены: WG и студенческие\n"
                 "Кнопка «Мой текст» присылает заготовленное сообщение.",
        )
    except Exception as e:
        logger.error(f"Не удалось отправить приветствие: {e}")
        return

    while True:
        try:
            logger.info("Ищу новые объявления...")
            ads = api.search_rentals(
                location=CONFIG["location"],
                distance_km=CONFIG["distance_km"],
                max_price=CONFIG["max_price"],
                min_rooms=CONFIG["min_rooms"],
                max_rooms=CONFIG["max_rooms"],
                min_size=CONFIG["min_size"],
                exclude=CONFIG["exclude"],
                sort_type="DATE_DESCENDING",
                pages=1,
                size=30,
            )

            new_ads = [ad for ad in ads if ad.id not in seen]
            # Жёсткий фильтр: только Osnabrück (PLZ 49xxx или город содержит Osnabrück)
            # Конкретные PLZ города Osnabrück
            OSNABRUECK_PLZ = {
                "49074", "49076", "49078", "49080",
                "49082", "49084", "49086", "49088", "49090"
            }

            filtered = []
            for ad in new_ads:
                zip_str = str(ad.zip_code or "").strip()
                city_str = (ad.city or "").lower()
                # Только точные PLZ Osnabrück или город содержит "osnabrück"
                if zip_str in OSNABRUECK_PLZ or "osnabrück" in city_str:
                    filtered.append(ad)
                else:
                    logger.info(f"Отфильтровано (PLZ={zip_str}, город={ad.city}): {ad.title[:60]}")
            new_ads = filtered
            new_ads.sort(key=lambda a: a.posted or "", reverse=True)

            if new_ads:
                if not seen:
                    # Первый запуск — только запоминаем, ничего не шлём
                    logger.info(f"Первый запуск: запоминаю {len(new_ads)} текущих объявлений, уведомления не шлю.")
                    for ad in new_ads:
                        seen.add(ad.id)
                    save_seen(seen)
                else:
                    logger.info(f"Найдено новых: {len(new_ads)}")
                    for ad in new_ads:
                        await send_notification(app.bot, ad)
                        seen.add(ad.id)
                        await asyncio.sleep(1.5)
                    save_seen(seen)
            else:
                logger.info("Новых объявлений нет.")

        except Exception as e:
            logger.error(f"Ошибка при поиске: {e}")

        sleep_time = CONFIG["check_interval"] + random.randint(-CONFIG["jitter"], CONFIG["jitter"])
        sleep_time = max(30, sleep_time)
        logger.info(f"Следующая проверка через {sleep_time} сек.")
        await asyncio.sleep(sleep_time)


async def main():
    if CONFIG["telegram_token"].startswith("ВАШ"):
        print("Ошибка: заполните telegram_token и chat_id в CONFIG!")
        return

    setup_translator()

    app = Application.builder().token(CONFIG["telegram_token"]).build()
    app.add_handler(CallbackQueryHandler(button_callback))

    # Запускаем поиск в фоне
    asyncio.create_task(search_loop(app))

    # Запускаем бота (обработка кнопок)
    await app.initialize()
    await app.start()
    await app.updater.start_polling()

    # Держим бота живым
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    asyncio.run(main())
