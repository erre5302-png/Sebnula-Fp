import asyncio
import html
import logging
import os
import random
from contextlib import suppress

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message
from dotenv import load_dotenv

from db import Database
from parser import (
    AnalysisResult,
    Deal,
    FetchError,
    Lot,
    analyze_lots,
    fetch_page,
    parse_amount_spec,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("funpay_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()

if not BOT_TOKEN or not ADMIN_ID_RAW.isdigit():
    raise RuntimeError(
        "Заполни BOT_TOKEN и числовой ADMIN_ID в файле .env "
        "или во вкладке Окружение (Environment) на хостинге."
    )

ADMIN_ID = int(ADMIN_ID_RAW)
PROXY_URL = os.getenv("PROXY_URL", "").strip() or None
INTERVAL_MIN = max(15, int(os.getenv("CHECK_INTERVAL_MIN", "45")))
INTERVAL_MAX = max(INTERVAL_MIN, int(os.getenv("CHECK_INTERVAL_MAX", "90")))

db = Database()
db.init_defaults(
    {
        "url": os.getenv("FUNPAY_URL", "https://funpay.com/lots/81/").strip(),
        "discount": os.getenv("DISCOUNT_PERCENT", "30").strip(),
        "min_price": os.getenv("MIN_PRICE", "50").strip(),
        "only_online": os.getenv("ONLY_ONLINE", "0").strip(),
        "keywords": os.getenv("KEYWORDS", "").strip(),
        "exclude_words": os.getenv("EXCLUDE_WORDS", "").strip(),
        "lot_amount": os.getenv("LOT_AMOUNT", "").strip(),
        "min_stock": os.getenv("MIN_STOCK", "0").strip(),
        "paused": "0",
    }
)

check_lock = asyncio.Lock()
last_stats: dict[str, str] = {
    "median": "—",
    "total": "0",
    "valid": "0",
    "amount_source": "",
}
router = Router()


def is_admin(message: Message) -> bool:
    return bool(message.from_user and message.from_user.id == ADMIN_ID)


def get_filter_summary() -> str:
    parts: list[str] = []
    kw = db.get_setting("keywords", "").strip()
    amt = db.get_setting("lot_amount", "").strip()
    excl = db.get_setting("exclude_words", "").strip()
    min_stock = int(float(db.get_setting("min_stock", "0") or "0"))

    if kw:
        parts.append(f"слова: {kw}")
    if amt:
        parts.append(f"кол-во: {amt}")
    if excl:
        parts.append(f"искл.: {excl}")
    if min_stock > 0:
        parts.append(f"наличие ≥ {min_stock}")

    return " | ".join(parts) if parts else "весь раздел"


def format_lot_attrs(lot: Lot) -> str:
    if lot.filter_attrs:
        items = [f"{k}: {v}" for k, v in lot.filter_attrs.items()]
        return ", ".join(items)
    if lot.columns:
        return ", ".join(lot.columns)
    return lot.server


def format_deal_message(deal: Deal, median: float) -> tuple[str, InlineKeyboardMarkup]:
    lot = deal.lot
    title = html.escape(lot.title[:220])
    seller = html.escape(lot.seller)
    online_badge = "🟢 онлайн" if lot.online else "⚪ оффлайн"

    attrs_str = format_lot_attrs(lot)
    attrs_line = f"<b>Параметры:</b> {html.escape(attrs_str)}\n" if attrs_str else ""
    stock_line = f"<b>Наличие:</b> {lot.stock}\n" if lot.stock is not None else ""
    filter_line = f"<b>Фильтр:</b> {html.escape(get_filter_summary())}\n"

    text = (
        f"🔥 <b>Выгодный лот (-{deal.discount_pct:.0f}% от рынка)</b>\n\n"
        f"<b>Цена:</b> {lot.price:.2f} {lot.currency} "
        f"(медиана по фильтру: {median:.2f} {lot.currency})\n"
        f"{filter_line}"
        f"{attrs_line}"
        f"{stock_line}"
        f"<b>Продавец:</b> {seller} ({online_badge})\n"
        f"<b>Описание:</b> {title}"
    )

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Открыть лот на FunPay", url=lot.url)]
        ]
    )
    return text, keyboard


async def fetch_and_analyze() -> tuple[str, list[Lot], dict[str, list[str]], AnalysisResult]:
    url = db.get_setting("url")
    discount = float(db.get_setting("discount", "30"))
    min_price = float(db.get_setting("min_price", "50"))
    only_online = db.get_setting("only_online", "0") == "1"
    keywords = db.get_setting("keywords", "")
    exclude_words = db.get_setting("exclude_words", "")
    lot_amount = db.get_setting("lot_amount", "")
    min_stock = int(float(db.get_setting("min_stock", "0") or "0"))

    page = await fetch_page(url, proxy=PROXY_URL)
    analysis = analyze_lots(
        lots=page.lots,
        min_price=min_price,
        discount_percent=discount,
        keywords_raw=keywords,
        exclude_raw=exclude_words,
        amount_raw=lot_amount,
        min_stock=min_stock,
        only_online=only_online,
    )
    return url, page.lots, page.available_filters, analysis


async def run_check_once(bot: Bot, manual: bool = False) -> str:
    async with check_lock:
        url, lots, _, analysis = await fetch_and_analyze()
        discount = float(db.get_setting("discount", "30"))

        last_stats["total"] = str(analysis.total_lots)
        last_stats["valid"] = str(analysis.valid_count)
        last_stats["amount_source"] = analysis.amount_match_source
        last_stats["median"] = (
            f"{analysis.median_price:.2f} {analysis.currency}"
            if analysis.median_price > 0
            else "мало данных (<3 лотов)"
        )

        is_first_run = not db.has_section_history(url)

        if is_first_run:
            db.upsert_lots(url, [(lot.lot_id, lot.price) for lot in lots])
            source_note = (
                f"\nПоиск количества: {analysis.amount_match_source}"
                if analysis.amount_match_source
                else ""
            )
            summary = (
                f"✅ Первичное сканирование завершено.\n"
                f"Раздел: {html.escape(url)}\n"
                f"Фильтр: <b>{html.escape(get_filter_summary())}</b>{source_note}\n"
                f"Лотов на странице: {analysis.total_lots} (под фильтр: <b>{analysis.valid_count}</b>)\n"
                f"Медиана по фильтру: <b>{last_stats['median']}</b>\n"
                f"Слежу за новыми лотами дешевле медианы на {discount:.0f}%+."
            )
            if not manual:
                await bot.send_message(ADMIN_ID, summary)
            return summary

        sent_count = 0
        for deal in analysis.deals:
            prev_price = db.get_seen_price(url, deal.lot.lot_id)
            is_new = prev_price is None
            is_price_drop = (
                prev_price is not None and deal.lot.price <= prev_price * 0.90
            )

            if is_new or is_price_drop:
                text, kb = format_deal_message(deal, analysis.median_price)
                await bot.send_message(
                    ADMIN_ID,
                    text,
                    reply_markup=kb,
                    disable_web_page_preview=True,
                )
                sent_count += 1
                await asyncio.sleep(0.4)

        db.upsert_lots(url, [(lot.lot_id, lot.price) for lot in lots])

        source_note = (
            f" ({analysis.amount_match_source})"
            if analysis.amount_match_source
            else ""
        )
        return (
            f"🔎 Проверка завершена.\n"
            f"Фильтр: <b>{html.escape(get_filter_summary())}</b>{source_note}\n"
            f"Лотов на странице: {analysis.total_lots} (под фильтр: <b>{analysis.valid_count}</b>)\n"
            f"Медиана по фильтру: <b>{last_stats['median']}</b>\n"
            f"Отправлено новых выгодных лотов: <b>{sent_count}</b>"
        )


async def monitor_loop(bot: Bot) -> None:
    await asyncio.sleep(2)
    consecutive_errors = 0

    while True:
        try:
            if db.get_setting("paused", "0") == "1":
                await asyncio.sleep(10)
                continue

            await run_check_once(bot, manual=False)
            consecutive_errors = 0
            delay = random.uniform(INTERVAL_MIN, INTERVAL_MAX)
        except FetchError as exc:
            consecutive_errors += 1
            logger.warning("FetchError (%d): %s", consecutive_errors, exc)
            if consecutive_errors == 3:
                await bot.send_message(
                    ADMIN_ID,
                    f"⚠️ 3 ошибки парсинга подряд:\n<code>{html.escape(str(exc))}</code>\n"
                    "Бот временно увеличил паузу и продолжит попытки.",
                )
            delay = min(INTERVAL_MAX * (1 + consecutive_errors), 600)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Неожиданная ошибка в цикле мониторинга: %s", exc)
            delay = INTERVAL_MAX

        await asyncio.sleep(delay)


@router.message(Command("start", "help"))
async def cmd_start(message: Message) -> None:
    if not is_admin(message):
        return
    await message.answer(
        "<b>Монитор цен FunPay активен.</b>\n\n"
        "<b>Основные команды:</b>\n"
        "/status — текущие фильтры и медиана\n"
        "/check — проверить раздел прямо сейчас\n"
        "/top — 5 самых дешёвых лотов по текущему фильтру\n"
        "/filters — какие фильтры и колонки есть на странице FunPay\n"
        "/pause | /resume — пауза / запуск\n\n"
        "<b>Настройка фильтров:</b>\n"
        "/url <code>ссылка</code> — сменить раздел FunPay\n"
        "/keywords <code>звезд|stars</code> (или <code>off</code>) — обязательные слова (запятая = И, | = ИЛИ, ё=е)\n"
        "/amount <code>2500</code> (или <code>2400-2600</code> / <code>off</code>) — количество в лоте\n"
        "/exclude <code>вход, аккаунт</code> (или <code>off</code>) — стоп-слова\n"
        "/minstock <code>0</code> — минимальное наличие в колонке «Наличие»\n"
        "/minprice <code>1000</code> — минимальная цена (отсечка мусора)\n"
        "/discount <code>25</code> — порог скидки от медианы (%)\n"
        "/online — переключить режим «только онлайн»\n\n"
        "<i>Пример для 2500 звёзд Telegram:</i>\n"
        "<code>/keywords звезд|stars</code>\n"
        "<code>/amount 2500</code>\n"
        "<code>/minprice 1000</code>\n"
        "<code>/top</code> — проверить, что в выборку попали нужные лоты"
    )


@router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    if not is_admin(message):
        return
    url = db.get_setting("url")
    paused = db.get_setting("paused", "0") == "1"
    state = "⏸ На паузе" if paused else "▶️ Работает"
    kw = db.get_setting("keywords", "") or "выкл"
    amt = db.get_setting("lot_amount", "") or "выкл"
    excl = db.get_setting("exclude_words", "") or "выкл"
    min_stock = db.get_setting("min_stock", "0") or "0"
    online = "да" if db.get_setting("only_online", "0") == "1" else "нет"

    await message.answer(
        f"<b>Статус:</b> {state}\n"
        f"<b>Раздел:</b> {html.escape(url)}\n"
        f"<b>Обязательные слова:</b> {html.escape(kw)}\n"
        f"<b>Количество в лоте:</b> {html.escape(amt)}\n"
        f"<b>Стоп-слова:</b> {html.escape(excl)}\n"
        f"<b>Мин. наличие:</b> {html.escape(min_stock)}\n"
        f"<b>Мин. цена:</b> {db.get_setting('min_price')}\n"
        f"<b>Порог скидки:</b> {db.get_setting('discount')}%\n"
        f"<b>Только онлайн:</b> {online}\n"
        f"<b>Выборка (последний скан):</b> {last_stats['valid']} из {last_stats['total']}\n"
        f"<b>Медиана по фильтру:</b> <b>{last_stats['median']}</b>"
    )


@router.message(Command("check"))
async def cmd_check(message: Message, bot: Bot) -> None:
    if not is_admin(message):
        return
    wait_msg = await message.answer("Проверяю раздел...")
    try:
        report = await run_check_once(bot, manual=True)
        await wait_msg.edit_text(report)
    except FetchError as exc:
        await wait_msg.edit_text(f"❌ Ошибка: {html.escape(str(exc))}")


@router.message(Command("top"))
async def cmd_top(message: Message) -> None:
    if not is_admin(message):
        return
    wait_msg = await message.answer("Ищу самые дешёвые лоты по фильтру...")
    try:
        async with check_lock:
            _, _, _, analysis = await fetch_and_analyze()
    except FetchError as exc:
        await wait_msg.edit_text(f"❌ Ошибка: {html.escape(str(exc))}")
        return

    if not analysis.cheapest:
        await wait_msg.edit_text(
            f"По текущему фильтру (<b>{html.escape(get_filter_summary())}</b>) "
            f"ничего не найдено (всего на странице: {analysis.total_lots}).\n"
            "Отправь /filters, чтобы посмотреть реальные названия и колонки на странице."
        )
        return

    median_str = (
        f"{analysis.median_price:.2f} {analysis.currency}"
        if analysis.median_price > 0
        else "мало данных (<3 лотов)"
    )
    source_line = (
        f"Поиск кол-ва: {analysis.amount_match_source}\n"
        if analysis.amount_match_source
        else ""
    )
    lines = [
        f"📊 <b>Топ-{len(analysis.cheapest)} самых дешёвых лотов</b>",
        f"Фильтр: <b>{html.escape(get_filter_summary())}</b>",
        f"{source_line}Подходит лотов: <b>{analysis.valid_count}</b> из {analysis.total_lots}",
        f"Медиана: <b>{median_str}</b>\n",
    ]
    for idx, lot in enumerate(analysis.cheapest, start=1):
        pct = ""
        if analysis.median_price > 0:
            diff = (1.0 - lot.price / analysis.median_price) * 100.0
            sign = "-" if diff >= 0 else "+"
            pct = f" ({sign}{abs(diff):.0f}%)"
        attrs = format_lot_attrs(lot)
        attrs_part = f" [{html.escape(attrs)}]" if attrs else ""
        title_short = html.escape(lot.title[:80])
        lines.append(
            f"{idx}. <b>{lot.price:.2f} {lot.currency}</b>{pct}{attrs_part} — "
            f"<a href='{html.escape(lot.url)}'>{title_short}</a>"
        )

    await wait_msg.edit_text("\n".join(lines), disable_web_page_preview=True)


@router.message(Command("filters"))
async def cmd_filters(message: Message) -> None:
    if not is_admin(message):
        return
    wait_msg = await message.answer("Смотрю структуру страницы FunPay...")
    try:
        async with check_lock:
            url, lots, avail_filters, _ = await fetch_and_analyze()
    except FetchError as exc:
        await wait_msg.edit_text(f"❌ Ошибка: {html.escape(str(exc))}")
        return

    lines = [
        f"🧩 <b>Структура раздела:</b> {html.escape(url)}",
        f"Всего лотов на странице: <b>{len(lots)}</b>\n",
    ]

    if avail_filters:
        lines.append("<b>Фильтры FunPay на странице:</b>")
        for fname, vals in list(avail_filters.items())[:8]:
            preview = ", ".join(vals[:12])
            if len(vals) > 12:
                preview += f" ... (+{len(vals) - 12})"
            lines.append(f"• <b>{html.escape(fname)}:</b> {html.escape(preview)}")
        lines.append("")
    else:
        lines.append("Выпадающих фильтров на странице не обнаружено (фильтрация пойдёт по колонкам и описанию).\n")

    if lots:
        lines.append("<b>Примеры первых 3 лотов:</b>")
        for lot in lots[:3]:
            attrs = format_lot_attrs(lot) or "нет"
            stock = str(lot.stock) if lot.stock is not None else "—"
            lines.append(
                f"• <b>{lot.price:.2f} {lot.currency}</b> | парам.: {html.escape(attrs)} | "
                f"наличие: {stock} | «{html.escape(lot.title[:70])}»"
            )

    await wait_msg.edit_text("\n".join(lines), disable_web_page_preview=True)


@router.message(Command("pause"))
async def cmd_pause(message: Message) -> None:
    if not is_admin(message):
        return
    db.set_setting("paused", "1")
    await message.answer("⏸ Мониторинг поставлен на паузу.")


@router.message(Command("resume"))
async def cmd_resume(message: Message) -> None:
    if not is_admin(message):
        return
    db.set_setting("paused", "0")
    await message.answer("▶️ Мониторинг возобновлён.")


@router.message(Command("amount"))
async def cmd_amount(message: Message) -> None:
    if not is_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Пример точного количества: <code>/amount 2500</code>\n"
            "Пример диапазона: <code>/amount 2400-2600</code>\n"
            "Отключить: <code>/amount off</code>"
        )
        return
    raw = parts[1].strip()
    try:
        parsed = parse_amount_spec(raw)
    except ValueError as exc:
        await message.answer(f"❌ {html.escape(str(exc))}")
        return

    if parsed is None:
        db.set_setting("lot_amount", "")
        await message.answer("✅ Фильтр по количеству отключён.")
        return

    low, high = parsed
    saved = str(low) if low == high else f"{low}-{high}"
    db.set_setting("lot_amount", saved)
    await message.answer(
        f"✅ Фильтр по количеству обновлён: <b>{saved}</b>.\n"
        "Отправь /top, чтобы сразу проверить выборку и медиану."
    )


@router.message(Command("keywords"))
async def cmd_keywords(message: Message) -> None:
    if not is_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Запятая = И (должны совпасть все слова), | = ИЛИ (синонимы):\n"
            "<code>/keywords звезд|stars</code>\n"
            "<code>/keywords звезд|stars, подарком</code>\n"
            "Отключить: <code>/keywords off</code>"
        )
        return
    raw = parts[1].strip()
    if raw.lower() in ("off", "нет", "выкл", "-"):
        db.set_setting("keywords", "")
        await message.answer("✅ Фильтр по обязательным словам отключён.")
    else:
        db.set_setting("keywords", raw)
        await message.answer(
            f"✅ Обязательные слова: <b>{html.escape(raw)}</b>\n"
            "Отправь /top, чтобы проверить выборку."
        )


@router.message(Command("exclude"))
async def cmd_exclude(message: Message) -> None:
    if not is_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Пример: <code>/exclude вход, аккаунт, премиум</code>\n"
            "Отключить: <code>/exclude off</code>"
        )
        return
    raw = parts[1].strip()
    if raw.lower() in ("off", "нет", "выкл", "-"):
        db.set_setting("exclude_words", "")
        await message.answer("✅ Стоп-слова отключены.")
    else:
        db.set_setting("exclude_words", raw)
        await message.answer(f"✅ Стоп-слова обновлены: <b>{html.escape(raw)}</b>")


@router.message(Command("minstock"))
async def cmd_minstock(message: Message) -> None:
    if not is_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Пример: <code>/minstock 2500</code>\nОтключить: <code>/minstock 0</code>"
        )
        return
    try:
        val = int(parts[1].strip().replace(" ", ""))
        if val < 0:
            raise ValueError
    except ValueError:
        await message.answer("Укажи целое неотрицательное число (или 0 для отключения).")
        return
    db.set_setting("min_stock", str(val))
    if val == 0:
        await message.answer("✅ Фильтр по минимальному наличию отключён.")
    else:
        await message.answer(f"✅ Минимальное наличие обновлено: <b>{val}</b>.")


@router.message(Command("discount"))
async def cmd_discount(message: Message) -> None:
    if not is_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Пример использования: <code>/discount 25</code>")
        return
    try:
        val = float(parts[1].replace(",", "."))
        if not (1 <= val <= 95):
            raise ValueError
    except ValueError:
        await message.answer("Укажи число от 1 до 95.")
        return
    db.set_setting("discount", str(val))
    await message.answer(f"✅ Порог скидки обновлён: <b>{val:.0f}%</b> от медианы.")


@router.message(Command("minprice"))
async def cmd_minprice(message: Message) -> None:
    if not is_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Пример использования: <code>/minprice 1000</code>")
        return
    try:
        val = float(parts[1].replace(",", "."))
        if val < 0:
            raise ValueError
    except ValueError:
        await message.answer("Укажи неотрицательное число.")
        return
    db.set_setting("min_price", str(val))
    await message.answer(f"✅ Минимальная цена обновлена: <b>{val:.2f}</b>.")


@router.message(Command("online"))
async def cmd_online(message: Message) -> None:
    if not is_admin(message):
        return
    new_val = "0" if db.get_setting("only_online", "0") == "1" else "1"
    db.set_setting("only_online", new_val)
    text = "только онлайн-продавцы" if new_val == "1" else "все продавцы"
    await message.answer(f"✅ Режим обновлён: <b>{text}</b>.")


@router.message(Command("url"))
async def cmd_url(message: Message, bot: Bot) -> None:
    if not is_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().startswith("https://funpay.com/"):
        await message.answer(
            "Укажи ссылку на раздел FunPay, например:\n"
            "<code>/url https://funpay.com/lots/81/</code>"
        )
        return
    new_url = parts[1].strip()
    db.set_setting("url", new_url)
    db.clear_section(new_url)
    await message.answer(
        f"✅ Раздел изменён на {html.escape(new_url)}. Делаю первичный скан..."
    )
    try:
        report = await run_check_once(bot, manual=True)
        await message.answer(report)
    except FetchError as exc:
        await message.answer(f"❌ Не удалось загрузить раздел: {html.escape(str(exc))}")


async def main() -> None:
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)

    monitor_task = asyncio.create_task(monitor_loop(bot))
    logger.info("Бот запущен.")

    try:
        await dp.start_polling(bot)
    finally:
        monitor_task.cancel()
        with suppress(asyncio.CancelledError):
            await monitor_task
        db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
